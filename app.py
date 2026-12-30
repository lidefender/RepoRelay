"""RepoRelay 桌面入口。"""
import hashlib
import json
import math
import os
import re
import sys
import time
from collections import deque
from threading import Event, get_ident, local as thread_local
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from functools import wraps
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, QPointF, QRect, QSettings, QSize, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QDesktopServices, QFontMetrics, QPalette, QPen, QTextCursor, QTextLayout, QTextOption,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMenu,
    QMessageBox, QProgressBar, QPushButton, QSpinBox, QSplitter, QStyle, QStyledItemDelegate,
    QStyleOptionViewItem, QTableWidget, QTableWidgetItem, QTextEdit, QTreeWidget, QTreeWidgetItem,
    QVBoxLayout, QWidget,
)

import catalog
import device_status
import device_ui
import dsh_pack_ui
import github_projects
import large_files
import manifest
import project_ui
import projects
import rules
import rules_ui
import scheduled_sync as scheduled
import updater
import worktree_ui
from accounts import Accounts
from key_wizard import KeyWizard
from relay import (LOCAL_WORKERS, LocalFolder, MergeConflict, MergePending, NET_WORKERS, NoRemote,
                   ScanCache, Stop, batch, code_tracked_dirs, finish_merge, inspect, inside_worktree, linked,
                   large_file_details, local_folders, open_in_file_manager, open_in_vscode, preview, preview_snapshot,
                   publish, pull, safe_abort_merge, save_snapshot, scan)
from version import APP_VERSION, RELEASES_PAGE_URL

CSS = """
QWidget {background:#f4f6fa;color:#182d45;font-size:14px;}
QLabel#title {font-size:24px;font-weight:700;}
QLabel#hint {color:#52677f;font-size:13px;}
QLabel#section {font-size:16px;font-weight:700;}
QPushButton {padding:4px 10px;background:white;border:1px solid #ced9e6;border-radius:6px;}
QPushButton:hover {background:#e5eefb;}
QPushButton#row_btn {padding:3px 8px;font-size:13px;border-radius:5px;}
QPushButton#row_btn:hover {background:#e5eefb;}
QPushButton#primary,QPushButton#primary_left,QPushButton#primary_menu {background:#1763cb;color:white;border:1px solid #1763cb;font-weight:bold;}
QPushButton#primary:hover,QPushButton#primary_left:hover,QPushButton#primary_menu:hover {background:#0e50a9;}
QPushButton#primary_left {border-right:1px solid #4d8ce0;border-top-right-radius:0;border-bottom-right-radius:0;}
QPushButton#primary_menu {border-left:0;border-top-left-radius:0;border-bottom-left-radius:0;padding:4px 0;min-width:26px;max-width:26px;}
QPushButton:disabled,QPushButton#primary:disabled,QPushButton#primary_left:disabled,QPushButton#primary_menu:disabled {background:#e5eaf1;color:#8491a6;border-color:#dde4ee;}
QMenu {background:white;border:1px solid #ced9e6;padding:4px;}
QMenu::item {padding:7px 14px;border-radius:4px;}
QMenu::item:selected {background:#e5eefb;color:#182d45;}
QMenuBar {background:white;border-bottom:1px solid #d6dfe9;padding:2px 8px;}
QMenuBar::item {padding:6px 12px;border-radius:4px;background:transparent;}
QMenuBar::item:selected {background:#e5eefb;color:#182d45;}
QMenuBar::item:disabled {color:#8491a6;}
QLineEdit, QTextEdit, QTableWidget, QTreeWidget {background:white;border:1px solid #d6dfe9;border-radius:7px;padding:6px;selection-background-color:#cfe3ff;selection-color:#12385a;}
QLineEdit {padding:4px 8px;}
QTableWidget {padding:4px;}
QTreeWidget {padding:0px;}
QTextEdit {padding:2px 6px;}
QTableWidget, QTreeWidget {alternate-background-color:#f7faff;}
QSplitter::handle {background:#d6dfe9;}
QSplitter::handle:hover {background:#a9c1db;}
QTableWidget QComboBox {padding:2px 4px;}
QHeaderView::section {background:#eaf0f7;color:#48607c;border:0;padding:2px 8px;font-weight:600;}
QProgressBar {border:0;background:#dbe3ed;}
QProgressBar::chunk {background:#10836c;}
"""

RESULT_SUCCESS = "成功"
RESULT_NOOP = "无需同步"
RESULT_SKIPPED = "跳过"
RESULT_CONFLICT = "冲突"
RESULT_FAILED = "失败"
RESULT_CATEGORIES = (RESULT_SUCCESS, RESULT_NOOP, RESULT_SKIPPED, RESULT_CONFLICT, RESULT_FAILED)
STAGE_PREVIEW = "预览阶段"
STAGE_EXECUTE = "执行阶段"
STAGE_BOTH = "预览阶段 → 执行阶段"
MODE_OPERATIONS = {
    "snapshot": "保存快照",
    "push": "预览并推送",
    "sync": "一键同步",
    "sync_snapshot": "一键提交本地快照并同步",
}
MODE_PREVIEW_TITLES = {
    "snapshot": "快照预览",
    "push": "预览",
    "sync": "同步预览",
    "sync_snapshot": "同步快照预览",
}
PREVIEW_MODES = {title: mode for mode, title in MODE_PREVIEW_TITLES.items()}
PREVIEW_ACTIONS = {
    "snapshot": lambda r, c, k: preview_snapshot(r, c, k),
    "push": lambda r, c, k: preview(r, c, k),
    "sync": lambda r, c, k: preview(r, c, k, sync=True, take_snapshot=False),
    "sync_snapshot": lambda r, c, k: preview(r, c, k, sync=True, take_snapshot=True),
}


@dataclass(frozen=True)
class LargeFilePause:
    reason: str
    detail: str
    suggestion: str
    category = RESULT_SKIPPED
    execution_result = "未执行（已提交大文件超限）"

    def __str__(self):
        return f"{self.reason}\n{self.detail}\n建议：{self.suggestion}"


@dataclass
class RepoResult:
    path: Path
    name: str
    mode: str
    operation: str
    stage: str
    category: str
    reason: str
    suggestion: str
    detail: str
    preview_result: str = ""
    execution_result: str = ""
    preview_failed: bool = False
    execution_failed: bool = False
    commit: str = ""


@dataclass
class BatchResult:
    operation: str
    mode: str
    status: str = "completed"
    message: str = ""
    items: list = field(default_factory=list)
    root: Path | None = None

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
    def preview_failed(self):
        return sum(1 for item in self.items if item.preview_failed)

    @property
    def execution_failed(self):
        return sum(1 for item in self.items if item.execution_failed)

    def get_item(self, path):
        target = Path(path)
        for item in self.items:
            if item.path == target:
                return item
        return None

    def replace_item(self, item):
        for index, old in enumerate(self.items):
            if old.path == item.path:
                self.items[index] = item
                return
        self.items.append(item)

    def summary_text(self):
        counts = self.counts
        body = (
            f"成功 {counts[RESULT_SUCCESS]} 个 · 无需同步 {counts[RESULT_NOOP]} 个"
            f" · 跳过 {counts[RESULT_SKIPPED]} 个 · 冲突 {counts[RESULT_CONFLICT]} 个"
            f" · 失败 {counts[RESULT_FAILED]} 个 · 共 {self.total} 个仓库"
            f" · 预览失败 {self.preview_failed} 个 · 执行失败 {self.execution_failed} 个"
        )
        if self.status == "empty":
            return f"{self.operation} · {self.message or '未选择可操作的仓库，未执行'} · {body}"
        if self.message:
            return f"{self.operation} · {self.message} · {body}"
        return f"{self.operation} · {body}"


@dataclass(frozen=True)
class ScheduledWorkspaceSnapshot:
    root: Path | None = None
    scan_ready: bool = False
    scanning: bool = False
    epoch: int = 0
    boundaries: tuple = ()
    worktrees: tuple = ()
    ignored: frozenset = frozenset()
    repo_paths: tuple = ()
    accounts: object = None


def _first_line(text):
    for line in str(text).splitlines():
        line = line.strip()
        if line:
            return line
    return ""


def _plan_parts(plan):
    return (
        tuple(getattr(plan, "changes", ()) or ()),
        tuple(getattr(plan, "skipped", ()) or ()),
        int(getattr(plan, "ahead", 0) or 0),
        int(getattr(plan, "behind", 0) or 0),
        bool(getattr(plan, "dirty", False)),
    )


def _plan_summary(mode, plan):
    changes, skipped, ahead, behind, dirty = _plan_parts(plan)
    if mode == "snapshot":
        head = f"待保存 {len(changes)} 项" if changes else "无本地改动"
        return f"{head} · 排除 {len(skipped)} 项"
    if mode == "push":
        return f"待提交 {len(changes)} 项 · 待推 {ahead} 个提交 · 排除 {len(skipped)} 项"
    if mode == "sync":
        return f"待推 {ahead} 个提交 · 待拉 {behind} 个提交" + (" · 有未保存改动" if dirty else "")
    return (f"待提交 {len(changes)} 项 · 待推 {ahead} 个提交 · 待拉 {behind} 个提交"
            f" · 排除 {len(skipped)} 项" + (" · 有未保存改动" if dirty else ""))


def _plan_detail_lines(mode, plan):
    changes, skipped, _, _, _ = _plan_parts(plan)
    lines = []
    for name, op in changes:
        lines.append(f"  {op}   {name!r}")
    for name, why in skipped:
        lines.append(f"  跳过   {name!r} · {why}")
    return lines


def _noop_reason(mode, plan):
    changes, skipped, ahead, behind, dirty = _plan_parts(plan)
    repo = getattr(plan, "repo", None)
    head = getattr(repo, "head", None)
    if mode == "snapshot":
        reason = "无本地改动，无需保存快照"
        if skipped:
            reason += f"（排除 {len(skipped)} 项）"
        return reason
    if mode == "push":
        reason = "无待提交内容，无需推送" if not changes and not ahead else "已是最新，无需推送"
        if skipped:
            reason += f"（排除 {len(skipped)} 项）"
        return reason
    if mode == "sync" and dirty:
        prefix = "空仓库" if not head else "已是最新"
        return f"{prefix}，工作区有未保存改动，一键同步不自动提交"
    if not head:
        return "空仓库，无需同步"
    if skipped and not changes and not ahead and not behind:
        return f"无合规改动，无需同步（排除 {len(skipped)} 项）"
    return "已是最新，无需同步"


def _is_noop_execution(text):
    return text in {"已是最新", "空仓库，无需同步"} or text.startswith("无需")


def _commit_from_result(text):
    match = re.search(r"(?<![0-9a-f])([0-9a-f]{7,40})(?![0-9a-f])", text)
    return match.group(1) if match else ""


def _suggestion_for(category, stage, mode, operation, reason):
    text = reason or ""
    if category == RESULT_CONFLICT:
        if "合并待提交" in text or "MERGE_HEAD" in text:
            return "请先完成合并（提交）或放弃合并（保留改动），再重新预览；不会自动重试未解决的合并状态"
        return "请先人工解决合并冲突并完成合并（提交），或放弃合并（保留改动），再重新预览；不会自动重试未解决的冲突"
    if category == RESULT_SKIPPED:
        return "如需处理该仓库，请重新发起预览并确认"
    if category == RESULT_FAILED:
        if "推送前复核发现" in text:
            return "请手动处理待推送提交中的大文件后重新预览，详见下方建议"
        if "已提交大文件检查失败" in text:
            return "请核对 Git 版本及本地提交对象是否完整后重新预览"
        if "已被忽略" in text:
            return "请在「已忽略」中恢复显示该仓库并重新扫描工作区后再重试"
        if "不在当前列表" in text:
            return "请重新扫描工作区，确认仓库仍受管理后再发起预览"
        if any(key in text for key in ("目录不存在", "不是目录", "路径不可用")):
            return "确认仓库路径存在且可访问，重新扫描后再重试"
        if any(key in text for key in ("合并冲突", "合并待提交", "MERGE_HEAD")):
            return "请先人工解决合并冲突并完成合并（提交）或放弃合并（保留改动），再重新预览；不会自动重试未解决的冲突"
        if "无法读取仓库状态" in text:
            return "确认仓库路径、Git 配置和权限后重新扫描再试"
        if any(key in text for key in ("私钥", "凭证", "认证", "权限")):
            return "检查账号凭证、私钥配置与远端权限后重新扫描并预览"
        if any(key in text for key in ("Git fetch 失败", "网络", "超时", "连接", "远端地址")):
            return "检查远端地址、网络连接和账号凭证后重新扫描并预览"
        if "已暂存的排除项" in text:
            return "先将已暂存的排除项移出暂存区（如 git reset -- <路径>）或手动处理后再重新预览"
        if "部分暂存" in text or "暂存区" in text or "暂存" in text:
            return "整理暂存区，使改动完整暂存或取消暂存后重新预览"
        if any(key in text for key in ("预览后", "已变化", "已更新", "状态变化")):
            return "重新预览以核对最新分支、暂存区和远端状态后再确认"
        if "未整合" in text:
            return "先使用「一键拉取」或「一键同步」整合远端提交后重新预览"
        if any(key in text for key in ("未提交的已跟踪改动", "保存当前快照")):
            return "先保存当前快照，或改用「一键提交本地快照并同步」"
        if "新顶层目录" in text:
            return "使用「项目建仓」独立管理新顶层目录，或处理暂存内容后重新预览"
        if any(key in text for key in ("重叠", "关联工作树", "父仓库")):
            return "先处理父仓库、子仓库或关联工作树的路径重叠后再重新预览"
        if "没有共同历史" in text:
            return "核对远端分支与共同历史，解决后再重新预览"
        if "钩子" in text or "索引" in text:
            return "检查仓库钩子与暂存区后重新预览"
        if "已保留" in text:
            return "本地提交已保留，排查远端拒绝原因后重新预览推送"
        if any(key in text for key in ("远端", "拒绝", "校验", "push")):
            return "检查远端状态、分支保护、账号权限或网络后重新预览"
        return f"查看详情并处理该仓库问题后，重新发起「{operation}」预览"
    if category == RESULT_NOOP:
        if any(key in text for key in ("未保存", "未自动提交")):
            return "如需同步未保存的本地改动，请先保存当前快照，或使用「一键提交本地快照并同步」"
        if "排除" in text:
            return "无需操作；已排除项不会提交，可在详情中核对原因"
        return "无需操作"
    return "无需操作"


def _external_fields(value):
    if value is None or isinstance(value, Exception):
        return None
    category = getattr(value, "category", None)
    if category not in RESULT_CATEGORIES:
        return None
    stage = getattr(value, "stage", STAGE_PREVIEW) or STAGE_PREVIEW
    default_preview_failed = category == RESULT_FAILED and stage == STAGE_PREVIEW
    default_execution_failed = category in (RESULT_CONFLICT, RESULT_FAILED) and stage != STAGE_PREVIEW
    return {
        "category": category,
        "stage": stage,
        "reason": str(getattr(value, "reason", "") or value).strip(),
        "suggestion": str(getattr(value, "suggestion", "") or "").strip(),
        "detail": str(getattr(value, "detail", "") or "").strip(),
        "preview_result": str(getattr(value, "preview_result", "") or "").strip(),
        "execution_result": str(getattr(value, "execution_result", "") or "").strip(),
        "preview_failed": bool(getattr(value, "preview_failed", default_preview_failed)),
        "execution_failed": bool(getattr(value, "execution_failed", default_execution_failed)),
        "commit": str(getattr(value, "commit", "") or "").strip(),
    }


def _make_repo_result(name, path, mode, preview=None, *, has_preview=True, execution=None,
                      has_execution=False, status="completed", message="", planned=False):
    path = Path(path)
    operation = MODE_OPERATIONS.get(mode, mode)

    def build(stage, category, reason, suggestion, detail, **extra):
        return RepoResult(path=path, name=name, mode=mode, operation=operation, stage=stage,
                          category=category, reason=reason, suggestion=suggestion, detail=detail, **extra)

    if has_preview and isinstance(preview, Exception):
        text = str(preview).strip()
        if isinstance(preview, (MergeConflict, MergePending)):
            reason = _first_line(text) or text or (
                "合并待提交，请先完成或放弃合并" if isinstance(preview, MergePending) else "合并冲突，请先人工处理")
            suggestion = _suggestion_for(RESULT_CONFLICT, STAGE_PREVIEW, mode, operation, reason)
            preview_result = f"冲突 · {text}" if text else "冲突"
            execution_result = "未执行（存在未解决的合并冲突）"
            detail = "\n".join([
                f"结果：{RESULT_CONFLICT}（{STAGE_PREVIEW}）",
                f"预览阶段：{preview_result}",
                f"执行阶段：{execution_result}",
                f"建议：{suggestion}",
            ])
            return build(STAGE_PREVIEW, RESULT_CONFLICT, reason, suggestion, detail,
                         preview_result=preview_result, execution_result=execution_result,
                         preview_failed=False, execution_failed=True)
        reason = _first_line(text) or text or "预览阶段失败"
        suggestion = _suggestion_for(RESULT_FAILED, STAGE_PREVIEW, mode, operation, reason)
        preview_result = f"预览失败 · {text}" if text else "预览失败"
        execution_result = "未执行（已取消预览）" if status == "cancelled" else "未执行（预览阶段失败）"
        detail = "\n".join([
            f"结果：{RESULT_FAILED}（{STAGE_PREVIEW}）",
            f"预览阶段：{preview_result}",
            f"执行阶段：{execution_result}",
            f"建议：{suggestion}",
        ])
        return build(STAGE_PREVIEW, RESULT_FAILED, reason, suggestion, detail,
                     preview_result=preview_result, execution_result=execution_result,
                     preview_failed=True, execution_failed=False)

    plan = preview if has_preview else None
    ext_preview = _external_fields(plan) if has_preview and plan is not None else None
    preview_plan = has_preview and plan is not None and ext_preview is None
    preview_result = f"预览成功 · {_plan_summary(mode, plan)}" if preview_plan else ""
    plan_lines = _plan_detail_lines(mode, plan) if preview_plan else []
    if ext_preview:
        preview_result = ext_preview["preview_result"] or f"{ext_preview['stage']}结果 · {ext_preview['reason']}"
        if ext_preview["detail"]:
            plan_lines.append(ext_preview["detail"])
        if not has_execution:
            reason = ext_preview["reason"] or _first_line(str(plan)) or "预览阶段未完成"
            suggestion = ext_preview["suggestion"] or _suggestion_for(
                ext_preview["category"], ext_preview["stage"], mode, operation, reason)
            detail = "\n".join([
                f"结果：{ext_preview['category']}（{ext_preview['stage']}）",
                f"预览阶段：{preview_result}",
                *plan_lines,
                f"执行阶段：{ext_preview['execution_result'] or '未执行（预览阶段未完成）'}",
                f"建议：{suggestion}",
            ])
            return build(ext_preview["stage"], ext_preview["category"], reason, suggestion, detail,
                         preview_result=preview_result,
                         execution_result=ext_preview["execution_result"] or "未执行（预览阶段未完成）",
                         preview_failed=ext_preview["preview_failed"],
                         execution_failed=ext_preview["execution_failed"],
                         commit=ext_preview["commit"])

    if has_execution and execution is not None:
        if isinstance(execution, Exception):
            text = str(execution).strip()
            category = RESULT_CONFLICT if isinstance(execution, (MergeConflict, MergePending)) else RESULT_FAILED
            stage = STAGE_EXECUTE
            reason = _first_line(text) or text or ("合并冲突" if category == RESULT_CONFLICT else "执行阶段失败")
            suggestion = _suggestion_for(category, stage, mode, operation, reason)
            if not preview_result:
                preview_result = f"预览成功 · {_plan_summary(mode, plan)}" if preview_plan else "预览成功"
            execution_result = f"{category} · {text}" if text else category
            conflict_files = ""
            if category == RESULT_CONFLICT and "合并冲突 · " in text:
                conflict_files = text.split("合并冲突 · ", 1)[1]
            lines = [f"结果：{category}（{stage}）", f"预览阶段：{preview_result}", f"执行阶段：{execution_result}"]
            lines.extend(plan_lines)
            if conflict_files:
                lines.append(f"冲突文件：{conflict_files}")
            lines.append(f"建议：{suggestion}")
            return build(stage, category, reason, suggestion, "\n".join(lines),
                         preview_result=preview_result, execution_result=execution_result,
                         preview_failed=False, execution_failed=True)

        ext_exec = _external_fields(execution)
        if ext_exec:
            stage = ext_exec["stage"]
            category = ext_exec["category"]
            reason = ext_exec["reason"] or _first_line(str(execution)) or "执行阶段未完成"
            suggestion = ext_exec["suggestion"] or _suggestion_for(category, stage, mode, operation, reason)
            if not preview_result:
                preview_result = f"预览成功 · {_plan_summary(mode, plan)}" if preview_plan else "预览成功"
            execution_result = ext_exec["execution_result"] or f"{category} · {reason}"
            lines = [f"结果：{category}（{stage}）", f"预览阶段：{preview_result}", f"执行阶段：{execution_result}"]
            lines.extend(plan_lines)
            if ext_exec["detail"]:
                lines.append(ext_exec["detail"])
            if ext_exec["commit"]:
                lines.append(f"提交哈希：{ext_exec['commit']}")
            lines.append(f"建议：{suggestion}")
            return build(stage, category, reason, suggestion, "\n".join(lines),
                         preview_result=preview_result, execution_result=execution_result,
                         preview_failed=ext_exec["preview_failed"] or (ext_preview or {}).get("preview_failed", False),
                         execution_failed=ext_exec["execution_failed"], commit=ext_exec["commit"])

        text = str(execution).strip()
        if not preview_result:
            preview_result = f"预览成功 · {_plan_summary(mode, plan)}" if preview_plan else "预览成功"
        if _is_noop_execution(text):
            category = RESULT_NOOP
            stage = STAGE_BOTH
            reason = text or "无需同步"
            suggestion = _suggestion_for(category, stage, mode, operation, reason)
            execution_result = text or "无需同步"
            lines = [f"结果：{category}（{stage}）", f"预览阶段：{preview_result}", f"执行阶段：{execution_result}"]
            lines.extend(plan_lines)
            lines.append(f"建议：{suggestion}")
            return build(stage, category, reason, suggestion, "\n".join(lines),
                         preview_result=preview_result, execution_result=execution_result)
        category = RESULT_SUCCESS
        stage = STAGE_BOTH
        commit = _commit_from_result(text)
        reason = text or "执行成功"
        if preview_plan:
            info = _plan_summary(mode, plan)
            if info and info not in reason:
                reason = f"{reason} · 预览：{info}"
        suggestion = "无需操作"
        execution_result = text or "执行成功"
        lines = [f"结果：{category}（{stage}）", f"预览阶段：{preview_result}", f"执行阶段：{execution_result}"]
        lines.extend(plan_lines)
        if commit:
            lines.append(f"提交哈希：{commit}")
        lines.append(f"建议：{suggestion}")
        return build(stage, category, reason, suggestion, "\n".join(lines),
                     preview_result=preview_result, execution_result=execution_result, commit=commit)

    if has_preview:
        if ext_preview:
            reason = ext_preview["reason"] or "预览阶段未完成"
            suggestion = ext_preview["suggestion"] or _suggestion_for(
                ext_preview["category"], ext_preview["stage"], mode, operation, reason)
            detail = ext_preview["detail"] or "\n".join([
                f"结果：{ext_preview['category']}（{ext_preview['stage']}）",
                f"预览阶段：{preview_result}",
                f"执行阶段：未执行",
                f"建议：{suggestion}",
            ])
            return build(ext_preview["stage"], ext_preview["category"], reason, suggestion, detail,
                         preview_result=preview_result, execution_result="未执行（预览阶段未完成）",
                         preview_failed=ext_preview["preview_failed"],
                         execution_failed=ext_preview["execution_failed"],
                         commit=ext_preview["commit"])
        summary = _plan_summary(mode, plan) if preview_plan else "预览成功"
        preview_result = f"预览成功 · {summary}" if preview_plan else "预览成功"
        if status == "cancelled" and planned:
            category = RESULT_SKIPPED
            stage = STAGE_PREVIEW
            reason = "已取消预览，未执行"
            suggestion = _suggestion_for(category, stage, mode, operation, message or reason)
            execution_result = "未执行（已取消预览）"
            lines = [f"结果：{category}（{stage}）", f"预览阶段：{preview_result}", f"执行阶段：{execution_result}"]
            lines.extend(plan_lines)
            if message:
                lines.append(f"说明：{message}")
            lines.append(f"建议：{suggestion}")
            return build(stage, category, reason, suggestion, "\n".join(lines),
                         preview_result=preview_result, execution_result=execution_result)
        category = RESULT_NOOP
        stage = STAGE_PREVIEW
        reason = _noop_reason(mode, plan) if preview_plan else "无需同步"
        suggestion = _suggestion_for(category, stage, mode, operation, reason)
        execution_result = "未执行（无需同步）"
        lines = [f"结果：{category}（{stage}）", f"预览阶段：{preview_result}", f"执行阶段：{execution_result}"]
        lines.extend(plan_lines)
        if status == "cancelled" and message:
            lines.append(f"说明：{message}")
        lines.append(f"建议：{suggestion}")
        return build(stage, category, reason, suggestion, "\n".join(lines),
                     preview_result=preview_result, execution_result=execution_result)

    reason = "无可展示的预览或执行结果"
    suggestion = f"查看详情并重新发起「{operation}」"
    detail = "\n".join([
        f"结果：{RESULT_NOOP}（{STAGE_PREVIEW}）",
        f"说明：{reason}",
        f"建议：{suggestion}",
    ])
    return build(STAGE_PREVIEW, RESULT_NOOP, reason, suggestion, detail)


def button(label, callback, primary=False):
    widget = QPushButton(label)
    if primary:
        widget.setObjectName("primary")
    widget.clicked.connect(callback)
    return widget


def line(layout, *widgets):
    row = QHBoxLayout()
    for w in widgets:
        if w is None:
            row.addStretch()
        else:
            row.addWidget(w)
    layout.addLayout(row)


def label(text, style="hint"):
    w = QLabel(text)
    w.setTextFormat(Qt.PlainText)
    w.setObjectName(style)
    return w


class PathWrapDelegate(QStyledItemDelegate):
    """目录列：按列宽最多两行换行并省略，保留完整 tooltip/复制与复选框/选中/禁用绘制。

    最多两行是为了在最坏连续超长中文路径组合下仍保证 800×600 显示 ≥3 行、
    1366×768 显示 ≥5 行；第二行放不下时截断并加省略号，完整路径仍由
    tooltip、右键“复制完整路径”与 Ctrl+C 提供。
    """

    MAX_LINES = 2

    def __init__(self, parent=None, minimum_height=38, vertical_padding=6,
                 max_lines=MAX_LINES):
        super().__init__(parent)
        self.minimum_height = minimum_height
        self.vertical_padding = vertical_padding
        self.max_lines = max(1, int(max_lines))

    @staticmethod
    def _wrap_option():
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        return option

    def _text_rect(self, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        view = self.parent()
        width = (view.columnWidth(index.column()) if isinstance(view, QTableWidget)
                 else option.rect.width())
        opt.rect = QRect(0, 0, max(1, width), 100000)
        style = opt.widget.style() if opt.widget is not None else QApplication.style()
        rect = style.subElementRect(QStyle.SE_ItemViewItemText, opt, opt.widget)
        if rect.width() <= 0:
            rect = QRect(4, 0, max(1, width - 8), 100000)
        return rect

    def natural_lines(self, text, font, width):
        layout = QTextLayout(text, font)
        layout.setTextOption(self._wrap_option())
        layout.beginLayout()
        lines = 0
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(max(1, width))
            lines += 1
        layout.endLayout()
        return max(1, lines)

    def display_text(self, text, font, width):
        """返回最多 max_lines 行的展示文本；超出时在末尾加省略号。"""
        text = str(text or "")
        if not text or self.natural_lines(text, font, width) <= self.max_lines:
            return text
        low, high = 0, len(text)
        best = "…"
        while low <= high:
            mid = (low + high) // 2
            candidate = text[:mid].rstrip() + "…"
            if self.natural_lines(candidate, font, width) <= self.max_lines:
                best = candidate
                low = mid + 1
            else:
                high = mid - 1
        return best

    def _lines_height(self, text, font, width):
        metrics = QFontMetrics(font)
        lines = min(self.natural_lines(text, font, width), self.max_lines)
        return max(1, lines) * metrics.lineSpacing()

    def sizeHint(self, option, index):
        text = str(index.data(Qt.DisplayRole) or "")
        rect = self._text_rect(option, index)
        metrics = QFontMetrics(option.font)
        lines = min(self.natural_lines(text, option.font, rect.width()), self.max_lines)
        single_height = max(self.minimum_height,
                            metrics.lineSpacing() + self.vertical_padding)
        if lines <= 1:
            height = single_height
        else:
            height = max(single_height + 2,
                         lines * metrics.lineSpacing() + self.vertical_padding)
        return QSize(rect.width() + 8, int(height))

    def paint(self, painter, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text = opt.text
        opt.text = ""
        widget = opt.widget
        style = widget.style() if widget is not None else QApplication.style()
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, widget)
        if not text:
            return
        # _text_rect 返回局部坐标用于尺寸/换行计算；绘制时需同时应用单元格
        # 左上角偏移（含横向滚动产生的负 left），否则滚动后文本停留在 viewport 原位。
        local_rect = self._text_rect(option, index)
        rect = QRect(option.rect.left() + local_rect.left(), option.rect.top(),
                     local_rect.width(), local_rect.height())
        metrics = QFontMetrics(opt.font)
        display = self.display_text(text, opt.font, rect.width())
        total = self._lines_height(display, opt.font, rect.width())
        y = rect.top() + max(0, (option.rect.height() - total) // 2)
        if not (opt.state & QStyle.State_Enabled):
            color = opt.palette.color(QPalette.Disabled, QPalette.Text)
        elif opt.state & QStyle.State_Selected:
            color = opt.palette.color(QPalette.HighlightedText)
        else:
            color = opt.palette.color(QPalette.Text)
        foreground = index.data(Qt.ForegroundRole)
        if foreground is not None:
            color = foreground.color() if hasattr(foreground, "color") else foreground
        painter.save()
        painter.setClipRect(option.rect)
        painter.setFont(opt.font)
        painter.setPen(QPen(color))
        layout = QTextLayout(display, opt.font)
        layout.setTextOption(self._wrap_option())
        layout.beginLayout()
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(max(1, rect.width()))
            line.setPosition(QPointF(rect.left(), y))
            y += metrics.lineSpacing()
        layout.endLayout()
        layout.draw(painter, QPointF(0, 0))
        painter.restore()


class SyncResultCenter(QWidget):
    """主窗口内的同步结果中心：按仓库展示分类、阶段、原因/建议与可展开详情。"""

    RESULT_COLUMN_WIDTHS = ((0, 170), (1, 78), (2, 132), (4, 200), (5, 96))
    RESULT_COMPACT_WIDTHS = ((0, 140), (1, 60), (2, 72), (4, 160), (5, 84))
    COMPACT_WIDTH_THRESHOLD = 1000

    def __init__(self, parent=None, *, on_retry_failed=None, on_retry_item=None,
                 on_layout_changed=None):
        super().__init__(parent)
        self.batch = None
        self.busy = False
        self.item_buttons = {}
        self._compact_columns = None
        self.on_retry_failed = on_retry_failed
        self.on_retry_item = on_retry_item
        self.on_layout_changed = on_layout_changed
        self._notifying_layout = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(1)
        header = QHBoxLayout()
        self.title_label = label("同步结果中心", "section")
        self.summary_label = label("尚未执行批量操作")
        self.summary_label.setWordWrap(True)
        header.addWidget(self.title_label)
        header.addWidget(self.summary_label, 1)
        layout.addLayout(header)
        retry_row = QHBoxLayout()
        self.retry_hint_label = label("批量操作结束后可对失败仓库重试")
        self.retry_hint_label.setWordWrap(True)
        self.retry_failed_button = QPushButton("仅重试失败仓库")
        self.retry_failed_button.clicked.connect(self._retry_failed_clicked)
        retry_row.addWidget(self.retry_hint_label, 1)
        retry_row.addWidget(self.retry_failed_button)
        layout.addLayout(retry_row)
        self.tree = QTreeWidget()
        self.tree.setColumnCount(6)
        self.tree.setHeaderLabels(["仓库", "分类", "阶段", "原因", "建议", "操作"])
        self.tree.setRootIsDecorated(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tree.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.tree.setWordWrap(True)
        header_view = self.tree.header()
        header_view.setStretchLastSection(False)
        for col, width in self.RESULT_COLUMN_WIDTHS:
            header_view.setSectionResizeMode(col, QHeaderView.Interactive)
            self.tree.setColumnWidth(col, width)
        header_view.setSectionResizeMode(3, QHeaderView.Stretch)
        self.tree.setMinimumHeight(32)
        self.tree.setMaximumHeight(230)
        layout.addWidget(self.tree)
        self.set_batch(None)

    def _notify_layout(self):
        if self.on_layout_changed is None or self._notifying_layout:
            return
        self._notifying_layout = True
        try:
            self.on_layout_changed()
        finally:
            self._notifying_layout = False

    def apply_column_layout(self, width=None):
        if width is None:
            width = self.tree.viewport().width()
            if width <= 0:
                width = self.width()
        if width <= 0:
            return False
        compact = width < self.COMPACT_WIDTH_THRESHOLD
        if compact == self._compact_columns:
            return False
        self._compact_columns = compact
        header = self.tree.header()
        header.setStretchLastSection(False)
        widths = self.RESULT_COMPACT_WIDTHS if compact else self.RESULT_COLUMN_WIDTHS
        for col, value in widths:
            header.setSectionResizeMode(col, QHeaderView.Interactive)
            self.tree.setColumnWidth(col, value)
        header.setSectionResizeMode(3, QHeaderView.Stretch)
        self.tree.doItemsLayout()
        return True

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.apply_column_layout(event.size().width()):
            self._notify_layout()

    def _max_top_level_row_height(self):
        self.tree.doItemsLayout()
        metrics = QFontMetrics(self.tree.font())
        row_height = max(1, metrics.lineSpacing())
        for index in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(index)
            rect = self.tree.visualItemRect(item)
            hint = self.tree.sizeHintForIndex(self.tree.indexFromItem(item))
            row_height = max(row_height, rect.height(), hint.height())
            widget = self.tree.itemWidget(item, 5)
            if widget is not None:
                row_height = max(row_height, widget.sizeHint().height() + 4)
        return int(row_height)

    def tree_required_height(self):
        """表头 + 可能需要的横向滚动条 + 至少一个完整结果行 + 控件内边距。"""
        self.tree.doItemsLayout()
        header = self.tree.header()
        header_height = max(header.height(), header.sizeHint().height())
        row_height = self._max_top_level_row_height()
        margins = self.tree.contentsMargins()
        chrome = margins.top() + margins.bottom()
        if chrome <= 0:
            chrome = self.tree.frameWidth() * 2
        viewport_width = self.tree.viewport().width()
        if viewport_width <= 0:
            viewport_width = max(1, self.tree.width() - 2 * chrome)
        fixed_width = sum(self.tree.columnWidth(col)
                          for col in range(self.tree.columnCount()) if col != 3)
        min_stretch = max(header.minimumSectionSize(), header.sectionSizeHint(3))
        vscroll_width = self.tree.verticalScrollBar().sizeHint().width()
        need_hscroll = (fixed_width + min_stretch) > max(1, viewport_width - vscroll_width)
        hscroll_height = self.tree.horizontalScrollBar().sizeHint().height() if need_hscroll else 0
        return int(header_height + row_height + hscroll_height + chrome)

    def minimum_required_height(self):
        tree_min = self.tree_required_height()
        self.tree.setMinimumHeight(tree_min)
        self.tree.setMaximumHeight(max(230, tree_min))
        width = self.width()
        if width <= 0:
            width = 772
        spacing = self.layout().spacing() if self.layout() is not None else 2
        title_width = self.title_label.sizeHint().width()
        summary_width = max(120, width - title_width - 8)
        summary_height = (self.summary_label.heightForWidth(summary_width)
                          if self.summary_label.hasHeightForWidth()
                          else self.summary_label.sizeHint().height())
        header_height = max(self.title_label.sizeHint().height(), summary_height)
        button_width = self.retry_failed_button.sizeHint().width()
        hint_width = max(120, width - button_width - 8)
        hint_height = (self.retry_hint_label.heightForWidth(hint_width)
                       if self.retry_hint_label.hasHeightForWidth()
                       else self.retry_hint_label.sizeHint().height())
        retry_height = max(self.retry_failed_button.sizeHint().height(), hint_height)
        margins = self.layout().contentsMargins() if self.layout() is not None else None
        top = margins.top() if margins is not None else 0
        bottom = margins.bottom() if margins is not None else 0
        return int(top + header_height + spacing + retry_height + spacing + tree_min + bottom)

    def _retry_failed_clicked(self):
        if self.on_retry_failed:
            self.on_retry_failed()

    def _retry_item_clicked(self, path):
        if self.on_retry_item:
            self.on_retry_item(path)

    def _add_placeholder(self, title, hint):
        item = QTreeWidgetItem([title, "", "", hint, "", ""])
        item.setToolTip(3, hint)
        self.tree.addTopLevelItem(item)

    def _sorted_items(self, batch):
        return sorted(batch.items, key=lambda item: (
            RESULT_CATEGORIES.index(item.category) if item.category in RESULT_CATEGORIES else 99,
            item.name, str(item.path)))

    def _refresh_retry_state(self):
        batch = self.batch
        failed_count = sum(1 for item in batch.items if item.category == RESULT_FAILED) if batch else 0
        conflict_count = sum(1 for item in batch.items if item.category == RESULT_CONFLICT) if batch else 0
        mode_ok = bool(batch and batch.mode in MODE_PREVIEW_TITLES)
        retry_enabled = bool(mode_ok and failed_count and not self.busy)
        self.retry_failed_button.setEnabled(retry_enabled)
        if self.busy:
            hint = "任务正在执行或等待确认，暂不可重试"
        elif batch is None:
            hint = "批量操作结束后可对失败仓库重试"
        elif not batch.items:
            hint = "当前批次没有可重试的仓库"
        elif not failed_count and conflict_count:
            hint = f"当前没有失败仓库可重试；{conflict_count} 个冲突仓库需先人工解决，再重新预览和确认"
        elif not failed_count:
            hint = "当前没有失败仓库可重试"
        elif not mode_ok:
            hint = "该批次缺少可重试的操作模式，请重新发起预览"
        else:
            suffix = f"；{conflict_count} 个冲突仓库需先人工解决，不会自动重试" if conflict_count else ""
            hint = f"可重试失败仓库 {failed_count} 个{suffix}"
        self.retry_hint_label.setText(hint)
        if retry_enabled:
            tip = ("仅选择当前结果中分类为失败的仓库，沿用原操作模式重新读取状态、生成预览并确认；"
                   "不处理成功、无需同步、跳过或冲突仓库")
        else:
            tip = hint
        self.retry_failed_button.setToolTip(tip)
        for button in self.item_buttons.values():
            button.setEnabled(retry_enabled)
        self._notify_layout()

    def set_busy(self, busy):
        self.busy = bool(busy)
        self._refresh_retry_state()

    def set_batch(self, batch):
        self.batch = batch
        self.item_buttons = {}
        self.tree.clear()
        if batch is None:
            self.summary_label.setText("尚未执行批量操作")
            self._add_placeholder("暂无同步结果", "批量操作结束后将在此按仓库展示成功、无需同步、跳过、冲突与失败结果")
            self._refresh_retry_state()
            return
        self.summary_label.setText(batch.summary_text())
        if not batch.items:
            self._add_placeholder("（空批次）", batch.message or "本批没有仓库")
            self._refresh_retry_state()
            return
        colors = {
            RESULT_SUCCESS: Qt.darkGreen,
            RESULT_SKIPPED: Qt.darkYellow,
            RESULT_CONFLICT: Qt.darkRed,
            RESULT_FAILED: Qt.darkRed,
            RESULT_NOOP: Qt.darkGray,
        }
        for result in self._sorted_items(batch):
            item = QTreeWidgetItem([
                result.name, result.category, result.stage, result.reason, result.suggestion, "",
            ])
            item.setData(0, Qt.UserRole, result)
            item.setToolTip(0, str(result.path))
            item.setToolTip(3, result.reason)
            item.setToolTip(4, result.suggestion)
            color = colors.get(result.category)
            if color is not None:
                item.setForeground(1, color)
            detail_text = result.detail or "无"
            detail = QTreeWidgetItem([f"详情：{detail_text}", "", "", "", "", ""])
            detail.setToolTip(0, detail_text)
            detail.setFirstColumnSpanned(True)
            item.addChild(detail)
            self.tree.addTopLevelItem(item)
            if result.category == RESULT_FAILED:
                retry = QPushButton("重试")
                retry.setObjectName("row_btn")
                retry.setToolTip("重新读取该仓库状态并生成预览，确认后仅按原操作模式重试该仓库")
                retry.clicked.connect(lambda checked=False, p=result.path: self._retry_item_clicked(p))
                self.tree.setItemWidget(item, 5, retry)
                self.item_buttons[result.path] = retry
            elif result.category == RESULT_CONFLICT:
                item.setText(5, "需人工处理冲突")
                item.setToolTip(5, "先人工解决合并冲突并完成合并，或放弃合并（保留改动），再重新预览并确认；不会自动重试未解决的冲突")
            item.setExpanded(result.category not in (RESULT_SUCCESS, RESULT_NOOP))
        self._refresh_retry_state()


class Worker(QThread):
    item = Signal(object, object)

    def __init__(self, task):
        super().__init__()
        self.task = task
        self.error = None

    def run(self):
        try:
            self.task(self.item.emit)
        except Exception as e:
            self.error = e


def confirm(parent, title, hint, text, action, commit=False, default_message=None):
    dlg = QDialog(parent)
    dlg.setWindowTitle(title)
    dlg.resize(800, 550)
    layout = QVBoxLayout(dlg)
    layout.addWidget(label(title, "title"))
    info = label(hint)
    info.setWordWrap(True)
    layout.addWidget(info)
    view = QTextEdit()
    view.setReadOnly(True)
    view.setPlainText(text)
    layout.addWidget(view)
    message = QLineEdit(default_message or datetime.now().strftime("同步工作区 %Y-%m-%d %H:%M"))
    ok = button(action, dlg.accept, True)
    if commit:
        line(layout, label("提交说明"), message)
        message.textChanged.connect(lambda s: ok.setEnabled(bool(s.strip())))
    cancel = button("取消", dlg.reject)
    line(layout, None, cancel, ok)
    cancel.setDefault(True)
    return message.text().strip() if dlg.exec() else None


def _manual_guard(action):
    """手动写操作入口与定时租约互斥：入口前原子登记手动占用，结束后释放。"""
    def decorator(method):
        @wraps(method)
        def wrapper(self, *args, **kwargs):
            if not self._begin_manual_guard(action):
                return None
            try:
                return method(self, *args, **kwargs)
            finally:
                self._end_manual_guard()
        return wrapper
    return decorator


class Window(QMainWindow):
    CATALOG_ROW_MIN = 38
    CATALOG_MIN_ROWS = 3
    CATALOG_TARGET_ROWS = 5
    CATALOG_LAYOUT_KEY = "catalog_layout_v1"
    CATALOG_LEGACY_KEYS = ("catalog_height", "catalog_panel_height", "catalog_view_height")
    LOWER_PANEL_MIN_HEIGHT = 100
    COLUMN_WIDTHS = ((1, 120), (2, 145), (3, 185), (5, 132))
    COMPACT_COLUMN_WIDTHS = ((1, 100), (2, 130), (3, 128), (5, 108))
    COMPACT_COLUMN4_WIDTH = 96

    def __init__(self, initial="", settings=None, *, check_updates=None, device_store_dir=None,
                 plan_path=None, scheduled_store=None, scheduled_clock=None,
                 scheduled_local_time=None, scheduled_tick_ms=30000):
        super().__init__()
        self.setWindowTitle("RepoRelay  ·  多仓库同步")
        self.resize(1190, 800)
        self.setMinimumSize(800, 600)
        self.settings = settings or QSettings("RepoRelay", "RepoRelay")
        self._applying_catalog_layout = False
        self._compact_columns = None
        self._catalog_layout_timer = QTimer(self)
        self._catalog_layout_timer.setSingleShot(True)
        self._catalog_layout_timer.timeout.connect(self._apply_catalog_layout)
        self._catalog_rows_timer = QTimer(self)
        self._catalog_rows_timer.setSingleShot(True)
        self._catalog_rows_timer.timeout.connect(self._relayout_catalog_rows)
        self._catalog_save_timer = QTimer(self)
        self._catalog_save_timer.setSingleShot(True)
        self._catalog_save_timer.timeout.connect(self._save_catalog_layout)
        self._catalog_saved_layout = self._load_saved_catalog_layout()
        self.accounts = Accounts(self.settings)
        self.device_store_dir = Path(device_store_dir) if device_store_dir is not None else None
        self.device_dialog = None
        self._close_after_device_refresh = False
        self._scheduled_timer_paused_for_close = False
        self._dsh_pack_dialog = None
        self.last_device_overview = None
        self.worker = None
        self.scan_token = None
        self.scan_entries = {}
        self.scan_scope = None
        self.scan_ready = False
        self.next_scan = None
        self._main_thread_id = get_ident()
        self._scheduled_store_override = scheduled_store
        self._scheduled_plan_path = Path(plan_path) if plan_path is not None else None
        self._scheduled_clock_override = scheduled_clock
        self._scheduled_local_time_override = scheduled_local_time
        self._scheduled_tick_ms = scheduled_tick_ms
        self.scheduled_store = None
        self.scheduled_engine = None
        self.scheduled_tick_timer = None
        self.scheduled_tick_worker = None
        self.scheduled_busy_tick_worker = None
        self._scheduled_tick_workers = set()
        self.scheduled_run_worker = None
        self.scheduled_dialog = None
        self.scheduled_last_batch = None
        self.scheduled_last_batches = {}
        self._scheduled_thread_context = thread_local()
        self._manual_guard_depth = 0
        self._workspace_epoch = 0
        self._folder_programmatic = False
        self._folder_change_warning_active = False
        self._scheduled_logged_skips = {}
        self._scheduled_logged_errors = {}
        self._scheduled_logged_persist = {}
        self.update_worker = None
        self.download_worker = None
        self.available_update = None
        self.root = None
        self.repos = {}
        self.worktrees = []
        self.boundaries = []
        self.ignored = set()
        self.extras = set()
        self.extra_owners = {}
        self.rows = {}
        self.folders = {}
        self.book = None
        self.missing = {}
        self.catalog_rows = {}
        self.catalog_overrides = {}
        self.row_states = {}
        self.events = {}
        self.preview_events = {}
        self.result_mode = None
        self.batch_target = None
        self.batch_result = None
        self.busy = False
        self.confirming = False
        self.panel = QWidget()
        self.setCentralWidget(self.panel)
        layout = QVBoxLayout(self.panel)
        layout.setContentsMargins(14, 6, 14, 6)
        layout.setSpacing(4)
        outer = layout
        self.controls = QWidget()
        outer.addWidget(self.controls)
        layout = QVBoxLayout(self.controls)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.update_button = button("更新", lambda: self.check_updates(silent=False))
        self.update_button.hide()
        line(layout, label("RepoRelay", "title"), label(f"多仓库同步  /  {APP_VERSION}"), None,
             self.update_button)
        self.folder = QLineEdit(initial or self.settings.value("root", ""))
        self.folder.setPlaceholderText("选择包含各个项目的 code 目录")
        self._folder_accepted_text = self.folder.text()
        self.folder.textChanged.connect(self._folder_changed)
        self.folder.returnPressed.connect(self.rescan)
        self.key = QLineEdit(self.settings.value("key", ""))
        self.key.setPlaceholderText("仅用于默认凭证。多账号请点右侧「管理账号」，每个仓库可单独选择")
        self.key.setClearButtonEnabled(True)
        self.key.textChanged.connect(self.default_key)
        line(layout, label("工作目录"), self.folder, button("选择目录", self.choose_root),
             button("重新扫描", self.rescan))
        self.manage = button("管理账号", self.manage_keys)
        self.manage.setText(f"管理账号 ({len(self.accounts.logins)})")
        line(layout, label("默认私钥"), self.key, button("选择私钥", self.choose_key), self.manage)
        self.summary = label("请选择工作目录")
        self.ignored_button = button("已忽略 (0)", self.manage_ignored)
        self.ignored_button.setEnabled(False)
        self.snapshot_button = button("保存当前快照", self.snapshot_only)
        self.snapshot_button.setToolTip("仅在本地当前分支提交合规改动，不拉取也不推送")
        self.edit_rules_button = button("编辑规则", self.edit_rules)
        self.edit_rules_button.setToolTip("编辑根目录 CLAUDE.md 或子仓库项目专有段，实时预览差异后可一键同步")
        self.rules_button = button("同步规则", self.sync_rules)
        self.rules_button.setToolTip("从工作区根目录 CLAUDE.md 离线同步通用与代码开发规则到勾选的子仓库，不改 Git 索引")
        sync_box = QWidget()
        sync_row = QHBoxLayout(sync_box)
        sync_row.setContentsMargins(0, 0, 0, 0)
        sync_row.setSpacing(0)
        self.sync_button = QPushButton("一键同步")
        self.sync_button.setObjectName("primary_left")
        self.sync_button.setToolTip("仅整合远端并推送已有提交，不自动提交未保存的本地改动")
        self.sync_button.clicked.connect(self.synchronize)
        self.sync_menu_button = QPushButton("▾")
        self.sync_menu_button.setObjectName("primary_menu")
        self.sync_menu_button.setFixedHeight(self.sync_button.sizeHint().height())
        self.sync_menu_button.setToolTip("展开更多同步选项")
        self.sync_menu = QMenu(self.sync_menu_button)
        self.sync_snapshot_action = self.sync_menu.addAction(
            "一键提交本地快照并同步", self.synchronize_with_snapshot)
        self.sync_menu_button.clicked.connect(self.open_sync_menu)
        sync_row.addWidget(self.sync_button)
        sync_row.addWidget(self.sync_menu_button)
        line(layout, self.summary, None, self.ignored_button,
             button("全选", lambda: self.select(True)), button("清空", lambda: self.select(False)))
        line(layout, self.edit_rules_button, self.rules_button, None, self.snapshot_button,
             button("一键拉取", self.download), button("预览并推送", self.prepare), sync_box)
        self.catalog_bar = QWidget()
        catalog_line = QHBoxLayout(self.catalog_bar)
        catalog_line.setContentsMargins(0, 0, 0, 0)
        self.catalog_label = label("")
        self.restore_button = button("恢复缺失仓库", self.restore_missing)
        catalog_line.addWidget(self.catalog_label)
        catalog_line.addStretch()
        catalog_line.addWidget(self.restore_button)
        self.catalog_bar.hide()
        layout.addWidget(self.catalog_bar)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(4)
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        layout = outer
        self.cancel_button = button("取消扫描", self.cancel_scan)
        self.cancel_button.hide()
        line(layout, self.progress, self.cancel_button)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["目录", "分支 / 操作", "远端分支 / 仓库", "GitHub 凭证", "状态与结果", "操作"])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(self.CATALOG_ROW_MIN)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        for col, width in self.COLUMN_WIDTHS:
            self.table.horizontalHeader().setSectionResizeMode(col, QHeaderView.Interactive)
            self.table.setColumnWidth(col, width)
        self._path_delegate = PathWrapDelegate(self.table, minimum_height=self.CATALOG_ROW_MIN, vertical_padding=6)
        self.table.setItemDelegateForColumn(0, self._path_delegate)
        self.table.itemChanged.connect(self.count)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.show_row_context_menu)
        self.table.installEventFilter(self)
        self.table.viewport().installEventFilter(self)
        self.table.horizontalHeader().sectionResized.connect(self._on_catalog_section_resized)
        self.result_center = SyncResultCenter(
            on_retry_failed=self.retry_failed_batches, on_retry_item=self.retry_failed_item,
            on_layout_changed=self._schedule_catalog_layout)
        self.details = QTextEdit()
        self.details.setReadOnly(True)
        self.details.setMinimumHeight(24)
        self.details.setToolTip(
            "保存当前快照仅在本地提交；一键同步仅整合已提交内容与远端并推送，"
            "展开右侧可一键提交本地快照并同步。一键拉取只在本地提交快照和合并。")
        self.details.setPlaceholderText(
            "保存快照仅本地提交；一键同步整合远端并推送；一键拉取整合远端。\n"
            "操作记录会显示在这里。遇到合并冲突时，仅暂停对应仓库。")
        self.lower_panel = QWidget()
        lower_layout = QVBoxLayout(self.lower_panel)
        lower_layout.setContentsMargins(0, 0, 0, 0)
        lower_layout.setSpacing(2)
        lower_layout.addWidget(self.result_center)
        lower_layout.addWidget(self.details, 1)
        self.lower_panel.setMinimumHeight(self.LOWER_PANEL_MIN_HEIGHT)
        self.catalog_splitter = QSplitter(Qt.Vertical)
        self.catalog_splitter.setObjectName("catalog_splitter")
        self.catalog_splitter.setChildrenCollapsible(False)
        self.catalog_splitter.setHandleWidth(6)
        self.catalog_splitter.addWidget(self.table)
        self.catalog_splitter.addWidget(self.lower_panel)
        self.catalog_splitter.setStretchFactor(0, 3)
        self.catalog_splitter.setStretchFactor(1, 2)
        self.catalog_splitter.splitterMoved.connect(self._on_catalog_splitter_moved)
        self.catalog_splitter.installEventFilter(self)
        self._update_catalog_minimums()
        outer.addWidget(self.catalog_splitter, 1)
        self.setup_menubar()
        self._init_scheduled_sync()
        if self.folder.text() and Path(self.folder.text()).is_dir():
            self.rescan()
        if check_updates is None:
            check_updates = (os.environ.get("QT_QPA_PLATFORM") != "offscreen"
                             and not os.environ.get("REPORELAY_NO_UPDATE_CHECK"))
        if check_updates:
            QTimer.singleShot(800, lambda: self.check_updates(silent=True))

    # ---------- 目录显示区布局、拖动记忆与路径显示 ----------

    @staticmethod
    def _valid_catalog_int(value, maximum):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        if isinstance(value, float):
            if not math.isfinite(value) or not value.is_integer():
                return None
            value = int(value)
        if value <= 0 or value > maximum:
            return None
        return value

    @staticmethod
    def _valid_catalog_float(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        number = float(value)
        if not math.isfinite(number) or number <= 0 or number > 100:
            return None
        return number

    def _parse_legacy_catalog_height(self, value):
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (bytes, bytearray)):
            try:
                value = value.decode("utf-8")
            except UnicodeDecodeError:
                return None
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return None
            try:
                number = float(text)
            except ValueError:
                try:
                    parsed = json.loads(text)
                except ValueError:
                    return None
                return self._parse_legacy_catalog_height(parsed)
        elif isinstance(value, (int, float)):
            number = float(value)
        elif isinstance(value, (list, tuple)):
            if not value:
                return None
            return self._parse_legacy_catalog_height(value[0])
        else:
            return None
        if not math.isfinite(number) or number <= 0 or number > 10000:
            return None
        return int(round(number))

    def _parse_saved_catalog_layout(self, raw):
        try:
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode("utf-8")
            if isinstance(raw, str):
                if not raw.strip():
                    return None
                data = json.loads(raw)
            elif isinstance(raw, dict):
                data = raw
            else:
                return None
        except (ValueError, TypeError, UnicodeDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        height = self._valid_catalog_int(data.get("catalog_height"), 10000)
        if height is None:
            return None
        if data.get("version") == 1:
            row_height = self._valid_catalog_int(data.get("row_height"), 500)
            dpi_scale = self._valid_catalog_float(data.get("dpi_scale"))
            if row_height is None or dpi_scale is None:
                return None
            return {"height": height, "row_height": row_height, "dpi_scale": dpi_scale}
        dpi_scale = self._valid_catalog_float(data.get("dpi_scale"))
        if dpi_scale is not None:
            return {"height": height, "row_height": None, "dpi_scale": dpi_scale, "legacy": True}
        row_height = self._valid_catalog_int(data.get("row_height"), 500)
        if row_height is not None and "dpi_scale" not in data:
            return {"height": height, "row_height": row_height, "dpi_scale": None}
        return None

    def _load_saved_catalog_layout(self):
        raw = self.settings.value(self.CATALOG_LAYOUT_KEY, None)
        if raw not in (None, ""):
            return self._parse_saved_catalog_layout(raw)
        for key in self.CATALOG_LEGACY_KEYS:
            value = self.settings.value(key, None)
            if value is None:
                continue
            height = self._parse_legacy_catalog_height(value)
            if height is None:
                return None
            return {"height": height, "row_height": None, "dpi_scale": None, "legacy": True}
        return None

    def _current_base_row_height(self):
        return max(1, int(self.table.verticalHeader().defaultSectionSize()))

    def _current_dpi_scale(self):
        try:
            scale = float(self.devicePixelRatioF())
        except (AttributeError, TypeError, ValueError):
            scale = 1.0
        return scale if math.isfinite(scale) and scale > 0 else 1.0

    def _catalog_chrome_height(self):
        height, viewport = self.table.height(), self.table.viewport().height()
        if viewport > 0 and height > viewport:
            return height - viewport
        return 52

    def _lower_min_height(self):
        layout = self.lower_panel.layout()
        layout_min = layout.minimumSize().height() if layout is not None else 0
        return max(self.LOWER_PANEL_MIN_HEIGHT, int(layout_min))

    def _catalog_rows_height(self, count):
        total = 0
        for row in range(count):
            height = (self.table.rowHeight(row) if row < self.table.rowCount()
                      else self.CATALOG_ROW_MIN)
            total += max(self.CATALOG_ROW_MIN, min(int(height), 59))
        return self._catalog_chrome_height() + total

    def _update_catalog_minimums(self):
        self.result_center.apply_column_layout()
        result_min = self.result_center.minimum_required_height()
        self.result_center.setMinimumHeight(result_min)
        self.table.setMinimumHeight(self._catalog_rows_height(self.CATALOG_MIN_ROWS))
        self.lower_panel.setMinimumHeight(self._lower_min_height())

    def _default_catalog_top(self, available, lower_min, handle):
        min3 = self._catalog_rows_height(self.CATALOG_MIN_ROWS)
        target5 = self._catalog_rows_height(self.CATALOG_TARGET_ROWS)
        max_top = available - handle - lower_min
        if max_top <= 0:
            return max(0, available - handle - lower_min)
        half = round(available * 0.50)
        if available >= 420 and target5 <= max_top:
            top = min(max(half, target5), max_top)
        else:
            top = max(min3, min(half, max_top))
        if max_top < min3:
            top = max_top
        return max(0, top)

    def _apply_catalog_layout(self):
        if self._applying_catalog_layout or not self.isVisible():
            return
        available = self.catalog_splitter.height()
        if available <= 0:
            return
        self._update_catalog_minimums()
        result_min = self.result_center.minimumHeight()
        lower_min = self._lower_min_height()
        handle = max(6, self.catalog_splitter.handleWidth())
        min3 = self._catalog_rows_height(self.CATALOG_MIN_ROWS)
        max_top = available - handle - lower_min
        top = None
        saved = self._catalog_saved_layout
        if saved is not None:
            height = float(saved["height"])
            saved_row = saved.get("row_height")
            saved_dpi = saved.get("dpi_scale")
            if saved_row:
                height *= self._current_base_row_height() / float(saved_row)
            elif saved_dpi:
                height *= self._current_dpi_scale() / float(saved_dpi)
            candidate = int(round(height))
            if candidate < min3:
                self._catalog_saved_layout = None
            else:
                top = max(min3, min(candidate, max_top))
        if top is None:
            top = self._default_catalog_top(available, lower_min, handle)
        sizes = self.catalog_splitter.sizes()
        children_total = max(sum(sizes), available - handle)
        lower_height = max(0, children_total - top)
        self.result_center.setMaximumHeight(
            max(result_min, min(240, int(lower_height * 0.6))))
        bottom = max(0, children_total - top)
        self._applying_catalog_layout = True
        try:
            self.catalog_splitter.setSizes([top, bottom])
        finally:
            self._applying_catalog_layout = False

    def _schedule_catalog_layout(self):
        if hasattr(self, "catalog_splitter"):
            self._catalog_layout_timer.start(0)

    def _on_catalog_splitter_moved(self, pos, index):
        if self._applying_catalog_layout:
            return
        sizes = self.catalog_splitter.sizes()
        if len(sizes) < 2 or sizes[0] <= 0:
            return
        self._catalog_saved_layout = {
            "height": int(sizes[0]),
            "row_height": self._current_base_row_height(),
            "dpi_scale": self._current_dpi_scale(),
        }
        self._catalog_save_timer.start(200)

    def _save_catalog_layout(self):
        saved = self._catalog_saved_layout
        if saved is None:
            return
        if not self.isVisible() or self.catalog_splitter.height() <= 0:
            return
        height = float(saved["height"])
        saved_row = saved.get("row_height")
        saved_dpi = saved.get("dpi_scale")
        if saved_row:
            height *= self._current_base_row_height() / float(saved_row)
        elif saved_dpi:
            height *= self._current_dpi_scale() / float(saved_dpi)
        height = int(round(height))
        if height <= 0 or height > 10000:
            return
        if height < self._catalog_rows_height(self.CATALOG_MIN_ROWS):
            return
        data = {
            "version": 1,
            "catalog_height": height,
            "row_height": self._current_base_row_height(),
            "dpi_scale": self._current_dpi_scale(),
        }
        self.settings.setValue(self.CATALOG_LAYOUT_KEY, json.dumps(data, ensure_ascii=False))
        self.settings.sync()
        self._catalog_saved_layout = {
            "height": data["catalog_height"],
            "row_height": data["row_height"],
            "dpi_scale": data["dpi_scale"],
        }

    def _schedule_catalog_rows(self):
        if self.scan_token is not None:
            return
        self._catalog_rows_timer.start(0)

    def _relayout_catalog_rows(self):
        if self.table.rowCount() > 0:
            self.table.resizeRowsToContents()
            for row in range(self.table.rowCount()):
                height = self.table.rowHeight(row)
                if height < self.CATALOG_ROW_MIN:
                    self.table.setRowHeight(row, self.CATALOG_ROW_MIN)
        self._update_catalog_minimums()

    def _on_catalog_section_resized(self, index, old, new):
        if index == 0:
            self._schedule_catalog_rows()

    def _apply_column_layout(self):
        width = self.table.viewport().width()
        if width <= 0:
            width = self.table.width() - 2
        if width <= 0:
            return
        compact = width < 1000
        if compact == self._compact_columns:
            return
        self._compact_columns = compact
        header = self.table.horizontalHeader()
        widths = self.COMPACT_COLUMN_WIDTHS if compact else self.COLUMN_WIDTHS
        for col, value in widths:
            header.setSectionResizeMode(col, QHeaderView.Interactive)
            self.table.setColumnWidth(col, value)
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        if compact:
            header.setSectionResizeMode(4, QHeaderView.Interactive)
            self.table.setColumnWidth(4, self.COMPACT_COLUMN4_WIDTH)
        else:
            header.setSectionResizeMode(4, QHeaderView.Stretch)
        self._schedule_catalog_rows()

    def _row_target_path(self, kind, key):
        if isinstance(key, Path):
            return key
        if kind == "catalog" and key is not None and self.root is not None:
            target = getattr(key, "target", None)
            if callable(target):
                try:
                    return target(self.root, self.catalog_overrides)
                except (Stop, OSError, ValueError, TypeError):
                    return None
        return None

    def _row_full_path(self, row):
        kind, key, _ = self._row_target(row)
        return self._row_target_path(kind, key)

    def _copy_current_row_path(self):
        row = self.table.currentRow()
        if row < 0:
            rows = sorted({index.row() for index in self.table.selectedIndexes()})
            row = rows[0] if rows else -1
        if row < 0:
            return False
        path = self._row_full_path(row)
        if path is None:
            return False
        self.copy_path_for(path)
        return True

    def eventFilter(self, obj, event):
        if obj is getattr(self, "catalog_splitter", None) and event.type() == QEvent.Resize:
            self._schedule_catalog_layout()
        if (event.type() == QEvent.KeyPress and event.key() == Qt.Key_C
                and (event.modifiers() & (Qt.ControlModifier | Qt.MetaModifier))
                and obj in (self.table, self.table.viewport())):
            if self._copy_current_row_path():
                return True
        return super().eventFilter(obj, event)

    def showEvent(self, event):
        super().showEvent(event)
        self.sync_button.ensurePolished()
        self.sync_menu_button.ensurePolished()
        button_height = max(self.sync_button.sizeHint().height(),
                            self.sync_menu_button.sizeHint().height())
        self.sync_button.setFixedHeight(button_height)
        self.sync_menu_button.setFixedHeight(button_height)
        self._apply_column_layout()
        self._schedule_catalog_layout()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "catalog_splitter"):
            self._apply_column_layout()
            self._schedule_catalog_layout()

    def setup_menubar(self):
        bar = self.menuBar()
        self._menus = []

        def add_menu(title):
            menu = QMenu(title, bar)
            bar.addMenu(menu)
            self._menus.append(menu)
            return menu

        repo_menu = add_menu("仓库")
        repo_menu.addAction("选择工作目录…", self.choose_root)
        repo_menu.addAction("重新扫描", self.rescan)
        repo_menu.addAction("全量重新扫描", lambda: self.rescan(full=True))
        repo_menu.addSeparator()
        repo_menu.addAction("新增其他目录项目…", self.add_external_project)
        repo_menu.addAction("项目建仓…", self.make_project)
        self.match_action = repo_menu.addAction("匹配 code 子仓库…", self.match_code)
        repo_menu.addSeparator()
        repo_menu.addAction("选择地址清单 JSON…", self.choose_catalog_file)
        self.reset_catalog_action = repo_menu.addAction("恢复默认清单位置", self.reset_catalog_file)
        self.reset_catalog_action.setEnabled(False)
        repo_menu.addAction("导出清单…", self.save_manifest)
        repo_menu.addAction("从清单恢复…", self.load_manifest)
        self.restore_action = repo_menu.addAction("恢复缺失仓库…", self.restore_missing)
        self.restore_action.setEnabled(False)
        self.ignored_action = repo_menu.addAction("已忽略项目 (0)", self.manage_ignored)
        self.ignored_action.setEnabled(False)

        account_menu = add_menu("账号")
        account_menu.addAction("管理账号…", self.manage_keys)
        account_menu.addAction("选择默认私钥…", self.choose_key)
        account_menu.addAction("账号授权向导…", self.key_wizard)

        sync_menu = add_menu("同步")
        sync_menu.addAction("保存当前快照", self.snapshot_only)
        sync_menu.addAction("一键拉取", self.download)
        sync_menu.addAction("预览并推送", self.prepare)
        sync_menu.addSeparator()
        sync_menu.addAction("一键同步", self.synchronize)
        sync_menu.addAction("一键提交本地快照并同步", self.synchronize_with_snapshot)
        sync_menu.addSeparator()
        sync_menu.addAction("编辑规则…", self.edit_rules)
        sync_menu.addAction("同步规则…", self.sync_rules)
        sync_menu.addSeparator()
        self.scheduled_action = sync_menu.addAction("定时自动同步…", self.open_scheduled_sync)
        sync_menu.addSeparator()
        self.device_status_action = sync_menu.addAction("多设备状态总览…", self.open_device_status)
        self.device_settings_action = sync_menu.addAction(
            "多设备状态设置…", self.open_device_settings)

        tools_menu = add_menu("工具")
        self.dsh_pack_action = tools_menu.addAction("DSH 配置打包与同步…", self.open_dsh_pack)
        self.clean_worktrees_action = tools_menu.addAction("清理过期工作树…", self.open_worktree_clean)

        help_menu = add_menu("帮助")
        self.check_update_action = help_menu.addAction("检查更新…", lambda: self.check_updates(silent=False))
        help_menu.addAction("打开发布页面", lambda: QDesktopServices.openUrl(QUrl(RELEASES_PAGE_URL)))

    def set_busy(self, busy):
        self.busy = bool(busy)
        if self.scan_token is not None:
            self.controls.setEnabled(not busy)
            self.cancel_button.setVisible(busy)
        else:
            self.panel.setEnabled(not self.busy)
        self.menuBar().setEnabled(not self.busy)
        self.result_center.set_busy(self.busy or self.confirming)

    def _set_confirming(self, value):
        self.confirming = bool(value)
        self.result_center.set_busy(self.busy or self.confirming)

    def warn(self, text):
        QMessageBox.warning(self, "RepoRelay", str(text))

    # ---------- 定时自动同步 ----------

    def _init_scheduled_sync(self):
        if self._scheduled_store_override is not None:
            store = self._scheduled_store_override
        else:
            path = (self._scheduled_plan_path if self._scheduled_plan_path is not None
                    else scheduled.default_plan_path())
            store = scheduled.PlanFileStore(path)
        self.scheduled_store = store
        self.scheduled_engine = scheduled.ScheduledSyncEngine(
            store,
            clock=self._scheduled_clock_override,
            local_time=self._scheduled_local_time_override,
            identity_for=self._scheduled_identity_for,
            scope_for=self._scheduled_scope_for,
            manual_busy=self._scheduled_manual_busy_reason,
            runner=None,
            scope_validator=self._scheduled_scope_valid,
        )
        errors = tuple(self.scheduled_engine.load_errors or ())
        if errors:
            self.log("定时自动同步计划文件加载错误 · " + "；".join(errors))
        report = self.scheduled_engine.last_start_report
        if report is not None:
            if report.missed:
                self.log(
                    f"定时自动同步启动恢复 · {len(report.missed)} 个计划错过应用未运行期间的槽位，"
                    "未自动补跑，已排到下一个未来时间")
            if report.recovered:
                self.log(
                    f"定时自动同步启动恢复 · {len(report.recovered)} 个计划上次执行中断，"
                    "已按已消费槽位处理且未自动重跑")
            if report.persist_error:
                self.log(f"定时自动同步启动恢复保存失败 · {report.persist_error}")
        try:
            interval = int(self._scheduled_tick_ms)
        except (TypeError, ValueError):
            interval = 30000
        if interval > 0:
            self.scheduled_tick_timer = QTimer(self)
            self.scheduled_tick_timer.setInterval(interval)
            self.scheduled_tick_timer.timeout.connect(self._scheduled_tick)
            self.scheduled_tick_timer.start()

    def _scheduled_workspace_snapshot(self):
        root = self.root
        ignored = frozenset(Path(p) for p in self.ignored)
        repo_paths = tuple(Path(p) for p in self.repos)
        return ScheduledWorkspaceSnapshot(
            root=Path(root) if root is not None else None,
            scan_ready=bool(self.scan_ready),
            scanning=self.scan_token is not None,
            epoch=int(self._workspace_epoch),
            boundaries=tuple(Path(p) for p in self.boundaries),
            worktrees=tuple(Path(p) for p in self.worktrees),
            ignored=ignored,
            repo_paths=repo_paths,
            accounts=self._accounts_snapshot(),
        )

    def _scheduled_scope_for(self, root):
        snapshot = getattr(self._scheduled_thread_context, "snapshot", None)
        if snapshot is None:
            if get_ident() != self._main_thread_id:
                return None
            snapshot = self._scheduled_workspace_snapshot()
        if not snapshot.scan_ready or snapshot.scanning or snapshot.root is None:
            return None
        if snapshot.epoch != self._workspace_epoch:
            return None
        try:
            root_path = Path(root)
        except (TypeError, ValueError):
            return None
        current = Path(snapshot.root)

        def norm(value):
            return os.path.normcase(os.path.normpath(str(value)))

        if norm(root_path) != norm(current):
            return None
        children = []
        for candidate in (*snapshot.boundaries, *snapshot.worktrees):
            try:
                if candidate == current or candidate.is_relative_to(current):
                    children.append(candidate)
            except (OSError, ValueError):
                continue
        ignored_paths = set(snapshot.ignored)
        workspace_repos = []
        for candidate in snapshot.repo_paths:
            try:
                if candidate == current or candidate.is_relative_to(current):
                    if candidate in ignored_paths:
                        continue
                    key = "." if candidate == current else candidate.relative_to(current).as_posix()
                    if key not in workspace_repos:
                        workspace_repos.append(key)
            except (OSError, ValueError):
                continue
        workspace_repos.sort()
        scope_root = Path(os.path.normpath(str(root)))
        return scheduled.WorkspaceScope(
            root=scope_root,
            children=tuple(children),
            ignored=frozenset(str(p) for p in snapshot.ignored),
            workspace_repos=tuple(workspace_repos),
        )

    def _scheduled_scope_valid(self):
        snapshot = getattr(self._scheduled_thread_context, "snapshot", None)
        if snapshot is None:
            return get_ident() == self._main_thread_id
        return snapshot.epoch == self._workspace_epoch

    def _scheduled_identity_for(self, repo):
        snapshot = getattr(self._scheduled_thread_context, "snapshot", None)
        accounts = snapshot.accounts if snapshot is not None and snapshot.accounts is not None else self.accounts
        return accounts.identity(repo.path, repo.url)

    def _scheduled_manual_busy_reason(self):
        if self.scan_token is not None:
            return "应用正在扫描工作区"
        if self.confirming:
            return "应用正在等待确认"
        if self.busy or self.worker is not None or self.download_worker is not None:
            return "应用正在执行手动同步或预览操作"
        dlg = getattr(self, "device_dialog", None)
        if dlg is not None:
            view = getattr(dlg, "view", None)
            if view is not None and (getattr(view, "is_loading", False)
                                     or getattr(view, "has_pending_workers", False)):
                return "多设备状态总览正在刷新"
        return ""

    def _scheduled_busy_message(self, action="执行手动操作"):
        engine = getattr(self, "scheduled_engine", None)
        if engine is None or not engine.is_busy():
            return ""
        lease = engine.active_lease()
        if lease is not None:
            label = scheduled.TRIGGER_LABELS.get(lease.trigger, lease.trigger)
            return (f"定时同步正在执行（计划 {lease.plan_id} · {label}），"
                    f"暂不能{action}；请等待完成后重试")
        return f"定时同步正在执行，暂不能{action}；请等待完成后重试"

    def _reject_if_scheduled_busy(self, action="执行手动操作"):
        message = self._scheduled_busy_message(action)
        if message:
            self.log(message)
            self.warn(message)
            return True
        return False

    def _begin_manual_guard(self, action="手动操作"):
        engine = getattr(self, "scheduled_engine", None)
        if self._manual_guard_depth > 0:
            self._manual_guard_depth += 1
            return True
        if engine is None:
            self._manual_guard_depth = 1
            self._workspace_epoch += 1
            return True
        ok, message = engine.begin_manual(f"应用正在执行手动操作（{action}）")
        if not ok:
            lease = engine.active_lease()
            if lease is not None:
                label = scheduled.TRIGGER_LABELS.get(lease.trigger, lease.trigger)
                message = (f"定时同步正在执行（计划 {lease.plan_id} · {label}），"
                           f"暂不能{action}；请等待完成后重试")
            else:
                message = message or f"定时同步正在执行，暂不能{action}；请等待完成后重试"
            self.log(message)
            self.warn(message)
            return False
        self._manual_guard_depth = 1
        self._workspace_epoch += 1
        return True

    def _end_manual_guard(self):
        if self._manual_guard_depth <= 0:
            return
        self._manual_guard_depth -= 1
        if self._manual_guard_depth == 0:
            self._workspace_epoch += 1
            engine = getattr(self, "scheduled_engine", None)
            if engine is not None:
                engine.end_manual()

    def _reject_if_range_busy(self, action):
        scheduled_busy = self._scheduled_busy_message(action)
        if scheduled_busy:
            self.log(scheduled_busy)
            self.warn(scheduled_busy)
            return True
        if self.scan_token is not None:
            message = f"工作区正在扫描，暂不能{action}；请等待扫描完成后再试"
            self.log(message)
            self.warn(message)
            return True
        if self.busy or self.worker is not None or self.download_worker is not None or self.confirming:
            message = f"任务正在执行或等待确认，暂不能{action}；请等待完成后再试"
            self.log(message)
            self.warn(message)
            return True
        return False

    def _restore_blocked_folder_change(self):
        restore = str(self.root) if self.root is not None else self._folder_accepted_text
        self._folder_programmatic = True
        self.folder.blockSignals(True)
        self.folder.setText(restore)
        self.folder.blockSignals(False)
        self._folder_programmatic = False
        message = "定时同步正在执行，暂不能修改工作目录；请等待完成后再切换"
        self.log(message)
        if not self._folder_change_warning_active:
            self._folder_change_warning_active = True
            self.warn(message)

    def _folder_changed(self, text):
        if self._folder_programmatic:
            return
        engine = getattr(self, "scheduled_engine", None)
        acquired = False
        if self._manual_guard_depth == 0 and engine is not None:
            try:
                ok, _message = engine.begin_manual("应用正在执行手动操作（修改工作区范围）")
            except Exception:
                ok = False
            if not ok:
                self._restore_blocked_folder_change()
                return
            self._manual_guard_depth = 1
            self._workspace_epoch += 1
            acquired = True
        try:
            self._folder_change_warning_active = False
            self._folder_accepted_text = text
            self.invalidate()
        finally:
            if acquired:
                self._end_manual_guard()

    def _log_scheduled_persist_error(self, plan_id, persist_error):
        if not persist_error:
            return
        if self._scheduled_logged_persist.get(plan_id) == persist_error:
            return
        self._scheduled_logged_persist[plan_id] = persist_error
        self.log(f"定时自动同步状态保存失败 · 计划 {plan_id} · {persist_error}")

    def _scheduled_tick(self):
        engine = getattr(self, "scheduled_engine", None)
        if engine is None:
            return
        workers = self._scheduled_tick_workers
        if workers:
            busy_worker = self.scheduled_busy_tick_worker
            if busy_worker is not None and busy_worker in workers:
                return
            lease = engine.active_lease() if engine.is_busy() else None
            if lease is None:
                return
            try:
                trigger_now = float(engine.clock.now())
            except Exception:
                trigger_now = None
            snapshot = self._scheduled_workspace_snapshot()
            worker = ScheduledTickWorker(
                self, engine, snapshot, skip_busy_only=True,
                busy_plan_id=lease.plan_id, trigger_now=trigger_now)
            self.scheduled_busy_tick_worker = worker
        else:
            snapshot = self._scheduled_workspace_snapshot()
            worker = ScheduledTickWorker(self, engine, snapshot)
        workers.add(worker)
        self.scheduled_tick_worker = worker
        worker.completed.connect(lambda report, error, w=worker: self._scheduled_tick_done(w, report, error))
        worker.start()

    def _scheduled_tick_done(self, worker, report, error):
        try:
            if error is not None:
                self.log(f"定时自动同步检查失败 · {error}")
            elif report is not None:
                self._handle_scheduled_tick_report(report)
        finally:
            workers = self._scheduled_tick_workers
            workers.discard(worker)
            if self.scheduled_busy_tick_worker is worker:
                self.scheduled_busy_tick_worker = None
            if self.scheduled_tick_worker is worker:
                self.scheduled_tick_worker = next(iter(workers), None)
            elif self.scheduled_tick_worker is None and workers:
                self.scheduled_tick_worker = next(iter(workers))
            if worker.isRunning():
                worker.wait(1000)
            worker.deleteLater()

    def _handle_scheduled_tick_report(self, report):
        for outcome in report.outcomes:
            if outcome.action == "ran":
                self._scheduled_logged_skips.pop(outcome.plan_id, None)
                self._scheduled_logged_errors.pop(outcome.plan_id, None)
                self._scheduled_logged_persist.pop(outcome.plan_id, None)
                self._handle_scheduled_batch(
                    outcome.plan_id, outcome.batch, scheduled.TRIGGER_SCHEDULED,
                    reason=outcome.reason, persist_error=outcome.persist_error)
            elif outcome.action == "skipped":
                reason = outcome.reason or "定时同步已跳过"
                if self._scheduled_logged_skips.get(outcome.plan_id) != reason:
                    self._scheduled_logged_skips[outcome.plan_id] = reason
                    trigger = scheduled.TRIGGER_LABELS.get(scheduled.TRIGGER_SCHEDULED, "定时")
                    self.log(f"定时自动同步跳过 · {trigger} · 计划 {outcome.plan_id} · {reason}")
                if outcome.persist_error:
                    self._log_scheduled_persist_error(outcome.plan_id, outcome.persist_error)
            elif outcome.action == "error":
                reason = outcome.reason or "定时同步调度错误"
                if self._scheduled_logged_errors.get(outcome.plan_id) != reason:
                    self._scheduled_logged_errors[outcome.plan_id] = reason
                    self.log(f"定时自动同步调度错误 · 计划 {outcome.plan_id} · {reason}")
                if outcome.persist_error:
                    self._log_scheduled_persist_error(outcome.plan_id, outcome.persist_error)
        if self.scheduled_dialog is not None:
            self.scheduled_dialog.refresh_status()

    def _scheduled_batch_to_result(self, batch):
        data = batch.to_app_dict()
        items = []
        for item_data in data["items"]:
            items.append(RepoResult(
                path=Path(item_data["path"]),
                name=item_data["name"],
                mode=item_data["mode"],
                operation=item_data["operation"],
                stage=item_data["stage"],
                category=item_data["category"],
                reason=item_data["reason"],
                suggestion=item_data["suggestion"],
                detail=item_data["detail"],
                preview_result=item_data["preview_result"],
                execution_result=item_data["execution_result"],
                preview_failed=item_data["preview_failed"],
                execution_failed=item_data["execution_failed"],
                commit=item_data["commit"],
            ))
        items.sort(key=lambda item: (
            RESULT_CATEGORIES.index(item.category) if item.category in RESULT_CATEGORIES else 99,
            item.name, str(item.path)))
        local_time = self.scheduled_engine.local_time if self.scheduled_engine is not None else None
        message_parts = [
            f"触发方式 {batch.trigger_label}",
            f"开始 {scheduled.format_local_time(batch.started_at, local_time)}",
            f"结束 {scheduled.format_local_time(batch.finished_at, local_time)}",
        ]
        if batch.unselected:
            message_parts.append(f"未选定 {len(batch.unselected)} 个")
        if batch.message:
            message_parts.append(str(batch.message))
        message = " · ".join(message_parts)
        return BatchResult(
            operation=MODE_OPERATIONS.get(batch.mode, batch.operation),
            mode=batch.mode,
            status="completed",
            message=message,
            items=items,
            root=Path(batch.root),
        )

    def _refresh_scheduled_repos(self, batch):
        if get_ident() != self._main_thread_id:
            return
        root = self.root
        if (root is None or not self.scan_ready or self.scan_token is not None
                or self.worker is not None or self.download_worker is not None
                or self.confirming):
            return
        dlg = getattr(self, "device_dialog", None)
        if dlg is not None:
            view = getattr(dlg, "view", None)
            if view is not None and (getattr(view, "is_loading", False)
                                     or getattr(view, "has_pending_workers", False)):
                return
        try:
            batch_root = Path(batch.root)
        except (TypeError, ValueError):
            return
        norm = lambda value: os.path.normcase(os.path.normpath(str(value)))
        if norm(batch_root) != norm(root):
            return
        refresh_actions = {
            scheduled.ACTION_PUSH, scheduled.ACTION_FAST_FORWARD,
            scheduled.ACTION_SNAPSHOT_PUSH, scheduled.ACTION_SNAPSHOT_ONLY,
        }
        seen = set()
        for item in batch.items:
            if getattr(item, "action", "") not in refresh_actions:
                continue
            try:
                path = Path(item.path)
            except TypeError:
                continue
            if path in seen:
                continue
            seen.add(path)
            if path in self.ignored or path not in self.repos or path not in self.rows:
                continue
            try:
                if not (path == root or path.is_relative_to(root)):
                    continue
            except (OSError, ValueError):
                continue
            previous = self.repos.get(path)
            if previous is None:
                continue
            try:
                updated = inspect(path)
            except Exception:
                continue
            if (updated.branch == previous.branch and updated.url == previous.url
                    and updated.remote == previous.remote and updated.target == previous.target):
                self.repos[path] = updated
                self.row_states[path] = updated

    def _handle_scheduled_batch(self, plan_id, batch, trigger, *, reason="", persist_error=""):
        if not isinstance(batch, scheduled.ScheduledBatchResult):
            self.log(f"定时自动同步返回结果无效 · 计划 {plan_id}")
            return None
        self.scheduled_last_batch = batch
        self.scheduled_last_batches[plan_id] = batch
        result = self._scheduled_batch_to_result(batch)
        self._publish_batch_result(result)
        local_time = self.scheduled_engine.local_time if self.scheduled_engine is not None else None
        self.log(
            f"定时自动同步 · {batch.summary_text()} · "
            f"开始 {scheduled.format_local_time(batch.started_at, local_time)} · "
            f"结束 {scheduled.format_local_time(batch.finished_at, local_time)}")
        for item in batch.items:
            first = _first_line(item.reason)
            self.log(f"【{item.name}】{item.category} · {item.action} · {first}")
        if batch.unselected:
            self.log("定时自动同步未选定仓库（不会自动同步） · " + "、".join(batch.unselected))
        if persist_error:
            self._log_scheduled_persist_error(plan_id, persist_error)
        if isinstance(reason, str) and reason.startswith("定时同步执行异常"):
            self.log(f"定时自动同步警告 · 计划 {plan_id} · {reason}")
        self._refresh_scheduled_repos(batch)
        if self.scheduled_dialog is not None:
            self.scheduled_dialog.refresh_status()
        return result

    def start_scheduled_run(self, plan_id, dialog=None):
        engine = getattr(self, "scheduled_engine", None)
        if engine is None:
            if dialog is not None:
                dialog.show_feedback("定时同步引擎尚未初始化", error=True)
            return False
        worker = self.scheduled_run_worker
        if worker is not None and worker.isRunning():
            message = "立即试跑正在执行，请等待完成"
            self.log("定时自动同步 · " + message)
            if dialog is not None:
                dialog.show_feedback(message, error=True)
            return False
        snapshot = self._scheduled_workspace_snapshot()
        worker = ScheduledRunWorker(self, engine, plan_id, snapshot)
        self.scheduled_run_worker = worker

        def done(outcome, error, w=worker):
            try:
                if error is not None:
                    message = f"立即试跑失败 · {error}"
                    self.log("定时自动同步" + message)
                    if dialog is not None:
                        dialog.show_feedback(message, error=True)
                elif outcome is not None:
                    if not outcome.started:
                        reason_text = outcome.reason or "立即试跑未开始"
                        self.log(
                            f"定时自动同步立即试跑未开始 · 计划 {outcome.plan_id} · {reason_text}")
                        if dialog is not None:
                            dialog.show_feedback(reason_text, error=True)
                    else:
                        self._scheduled_logged_skips.pop(outcome.plan_id, None)
                        self._scheduled_logged_errors.pop(outcome.plan_id, None)
                        self._scheduled_logged_persist.pop(outcome.plan_id, None)
                        self._handle_scheduled_batch(
                            outcome.plan_id, outcome.batch, scheduled.TRIGGER_MANUAL,
                            reason=outcome.reason, persist_error=outcome.persist_error)
                        if dialog is not None:
                            dialog.refresh_status()
                            if outcome.batch is not None:
                                dialog.show_feedback(
                                    "立即试跑完成 · " + outcome.batch.summary_text(), error=False)
            finally:
                if self.scheduled_run_worker is w:
                    self.scheduled_run_worker = None
                if w.isRunning():
                    w.wait(1000)
                w.deleteLater()
                if dialog is not None:
                    dialog.set_running(False)

        worker.completed.connect(done)
        worker.start()
        if dialog is not None:
            dialog.set_running(True)
        return True

    def open_scheduled_sync(self):
        if self.scheduled_dialog is not None:
            self.scheduled_dialog.show()
            self.scheduled_dialog.raise_()
            self.scheduled_dialog.activateWindow()
            self.scheduled_dialog.refresh_status()
            return
        dlg = ScheduledSyncDialog(self, self)
        self.scheduled_dialog = dlg
        dlg.show()

    # ---------- 多设备同步状态总览 ----------

    def _device_store_dir(self):
        if self.device_store_dir is not None:
            return Path(self.device_store_dir)
        return device_status.default_store_dir()

    def _device_busy(self):
        engine = getattr(self, "scheduled_engine", None)
        return bool(self.busy or self.worker is not None or self.download_worker is not None
                    or self.confirming or self.scan_token is not None
                    or (engine is not None and engine.is_busy()))

    def _accounts_snapshot(self):
        clone = Accounts.__new__(Accounts)
        clone.settings = None
        clone.keys = dict(self.accounts.keys)
        clone.gh = set(self.accounts.gh)
        clone.prefer = dict(self.accounts.prefer)
        clone.pins = dict(self.accounts.pins)
        clone.removed = set(self.accounts.removed)
        clone.legacy = self.accounts.legacy
        return clone

    def _device_provider_factory(self, guard=None):
        """在主线程快照工作区、设置与凭证，返回供后台线程执行的数据源。"""
        def is_current():
            return guard is None or guard.is_current()

        def stale_overview(active_settings, message=None):
            detail = message or device_status.PUBLISH_STALE_MESSAGE
            overview = device_status.build_overview(
                active_settings, (),
                pull_result=device_status.PullResult(
                    False, device_status.DEVICE_UNKNOWN, message=detail))
            if detail not in overview.message:
                overview = replace(
                    overview, message=overview.message + "；" + detail)
            return overview

        root = self.root
        settings = device_status.DeviceSettings.load(self.settings)
        busy_now = self._device_busy()
        store_dir = self._device_store_dir() if settings.enabled else None
        clone = self._accounts_snapshot()
        repo_urls = {Path(p): str(r.url) for p, r in self.repos.items()}
        paths = []
        identities = {}
        fallback = None
        if root is not None:
            ignored = {Path(p) for p in self.ignored}
            worktrees = tuple(Path(p) for p in self.worktrees)

            def skip_repo(path):
                return path in ignored or any(
                    path == wt or wt in path.parents for wt in worktrees)

            candidates = {Path(p) for p in (*self.rows, *self.repos)}
            paths = sorted((p for p in candidates if not skip_repo(p)), key=str)
            for p in paths:
                url = repo_urls.get(p, "")
                identities[p] = clone.identity(p, url) if url else clone.identity(p, "")
            if not paths:
                extras = sorted(
                    (Path(p) for p in self.extras
                     if Path(p).is_dir() and not linked(Path(p))
                     and not skip_repo(Path(p))),
                    key=str)
                fallback = (Path(root), skip_repo, extras, clone)
        secret_paths = set()
        if clone.legacy:
            secret_paths.add(str(clone.legacy))
        for ident in identities.values():
            if getattr(ident, "filename", ""):
                secret_paths.add(str(ident.filename))
        store_key = ""
        if settings.enabled and store_dir is not None:
            store_key = clone.identity(store_dir, settings.remote)
            if store_key.filename:
                secret_paths.add(str(store_key.filename))
        secret_paths = tuple(sorted(secret_paths))
        known_repos = list(self.repos.values())
        for value in self.row_states.values():
            if hasattr(value, "url") and hasattr(value, "path"):
                known_repos.append(value)
        protected_remotes = sorted({
            str(r.url) for r in known_repos if str(getattr(r, "url", "")).strip()})
        protected_paths = []
        if root is not None:
            protected_paths.append(Path(root))
        protected_paths.extend(sorted({
            Path(p) for p in (*self.rows, *self.repos, *self.boundaries, *self.worktrees)
        }, key=str))

        def sanitized(states):
            if not secret_paths:
                return states
            return [replace(state, reason=device_status.redact(
                state.reason, secret_paths=secret_paths)) for state in states]

        def measure_local(fetch):
            states = []
            if paths:
                for p in paths:
                    if not is_current():
                        return sanitized(states)
                    states.append(device_status.measure_repo(
                        p, identities.get(p, ""), fetch=fetch))
            elif fallback is not None:
                if not is_current():
                    return sanitized(states)
                fb_root, fb_skip, fb_extras, fb_accounts = fallback

                def identity_for(p):
                    try:
                        repo = inspect(p)
                    except Exception:
                        return fb_accounts.identity(p, "")
                    return fb_accounts.identity(p, repo.url)

                measurement = device_status.measure_workspace(
                    fb_root, identity_for=identity_for, fetch=fetch,
                    exclude=lambda p: fb_skip(p) or not is_current())
                seen = set()
                for state in measurement.repos:
                    if state.repo_path is None:
                        continue
                    p = Path(state.repo_path)
                    if fb_skip(p):
                        continue
                    seen.add(p)
                    states.append(state)
                for ext in fb_extras:
                    if not is_current():
                        return sanitized(states)
                    if fb_skip(ext):
                        continue
                    if ext not in seen:
                        states.append(device_status.measure_repo(
                            ext, identity_for(ext), fetch=fetch))
            return sanitized(states)

        def provider():
            if not is_current():
                return stale_overview(settings)
            if not settings.enabled:
                states = measure_local(fetch=False)
                if not is_current():
                    return stale_overview(settings)
                overview = device_status.collect_overview(settings, states)
                if busy_now:
                    overview = replace(
                        overview,
                        message=overview.message + "（工作区扫描或任务进行中，本次仅展示本机信息）")
                return overview
            if busy_now:
                states = measure_local(fetch=False)
                if not is_current():
                    return stale_overview(settings)
                pull = device_status.PullResult(
                    False, device_status.DEVICE_UNKNOWN,
                    message="工作区扫描或任务进行中，本次未核验远端也未上报快照（其他设备状态未知）")
                return device_status.build_overview(settings, states, pull_result=pull)
            try:
                normalized = settings.normalized()
                if not normalized.device_id:
                    raise device_status.DeviceSettingsError(
                        "设备快照设置无效：尚未生成设备 ID，请打开多设备状态设置重新保存")
                active = normalized.ensure_device()
            except device_status.DeviceSettingsError as exc:
                states = measure_local(fetch=False)
                if not is_current():
                    return stale_overview(settings)
                return device_status.build_overview(
                    settings, states,
                    pull_result=device_status.PullResult(
                        False, device_status.DEVICE_INVALID, message=str(exc)))
            store = device_status.SnapshotStore(
                active, store_dir, protected_remotes=protected_remotes,
                protected_paths=protected_paths)
            try:
                store.validate_config()
            except device_status.DeviceSettingsError as exc:
                states = measure_local(fetch=False)
                if not is_current():
                    return stale_overview(active)
                return device_status.build_overview(
                    active, states,
                    pull_result=device_status.PullResult(
                        False, device_status.DEVICE_INVALID, message=str(exc)))
            states = measure_local(fetch=True)
            if not is_current():
                return stale_overview(active)
            publish_note = ""
            if states:
                published = device_status.report_snapshot(
                    active, states, key=store_key, store=store,
                    protected_remotes=protected_remotes, protected_paths=protected_paths,
                    is_current=is_current)
                if published.state == device_status.PUBLISH_STALE or (
                        not published.ok and not is_current()):
                    return stale_overview(
                        active,
                        published.message
                        if published.state == device_status.PUBLISH_STALE else None)
                if not published.ok:
                    publish_note = f"本机快照上报未完成：{published.message}"
            else:
                publish_note = "本机暂无可上报仓库，未上报本机快照"
            if not is_current():
                return stale_overview(active)
            overview = device_status.collect_overview(
                active, states, key=store_key, store=store,
                protected_remotes=protected_remotes, protected_paths=protected_paths)
            if publish_note:
                overview = replace(overview, message=overview.message + "；" + publish_note)
            return overview

        return provider

    def _device_overview_updated(self, overview):
        self.last_device_overview = overview

    def open_device_status(self):
        scheduled_busy = self._scheduled_busy_message("打开多设备状态总览")
        if scheduled_busy:
            return self.warn(scheduled_busy)
        if self._device_busy():
            return self.warn("扫描或任务正在进行，请等待结束后再打开多设备状态总览")
        self._close_after_device_refresh = False
        if getattr(self, "_scheduled_timer_paused_for_close", False):
            timer = getattr(self, "scheduled_tick_timer", None)
            engine = getattr(self, "scheduled_engine", None)
            if timer is not None and (engine is None or not engine.status().stopped):
                timer.start()
            self._scheduled_timer_paused_for_close = False
        if self.device_dialog is not None:
            self.device_dialog.reopen()
            return
        dlg = device_ui.DeviceStatusDialog(
            self, provider_factory=self._device_provider_factory,
            on_open_preview=self.open_device_preview,
            on_open_settings=lambda: self.open_device_settings(parent=self.device_dialog),
            auto_load=True)
        dlg.view.updated.connect(self._device_overview_updated)
        dlg.view.workers_idle.connect(self._device_view_idle)
        self.device_dialog = dlg
        dlg.show()

    def open_device_settings(self, *, parent=None):
        if self.worker or self.download_worker:
            return self.warn("任务仍在执行，请等待结束后再打开多设备状态设置")
        scheduled_busy = self._scheduled_busy_message("打开多设备状态设置")
        if scheduled_busy:
            return self.warn(scheduled_busy)
        dlg = device_ui.DeviceSettingsDialog(
            self.settings, parent if parent is not None else self,
            accounts=self.accounts, credential_path=self._device_store_dir())
        dlg.exec()
        saved = dlg.saved
        dlg.deleteLater()
        if saved is None:
            return
        self.log(
            f"多设备状态设置已保存 · {'已开启' if saved.enabled else '已关闭'} · "
            f"设备 {saved.device_name or '未命名'}")
        self._refresh_device_status_if_open()

    def _refresh_device_status_if_open(self):
        dlg = self.device_dialog
        if dlg is None:
            return
        active = (dlg.view.is_loading or dlg.view.has_pending_workers
                  or dlg._close_pending or dlg.view._closing)
        if not dlg.isVisible():
            if active:
                dlg.cancel_refresh(wait_close=True)
            return
        if dlg._close_pending or dlg.view._closing:
            if active:
                dlg.cancel_refresh(wait_close=True)
            return
        if self._device_busy():
            if active:
                dlg.cancel_refresh(wait_close=False)
            return
        dlg.view.refresh()

    def _device_view_idle(self):
        if not self._close_after_device_refresh:
            return
        dlg = self.device_dialog
        if dlg is not None and dlg.view.has_pending_workers:
            return
        self._close_after_device_refresh = False
        if self.isVisible():
            QTimer.singleShot(0, self.close)

    def open_device_preview(self, path, mode):
        def reject(message):
            self.log(f"多设备状态总览进入预览被拒绝 · {message}")
            raise Stop(message)

        if not self.root:
            reject("请先选择并扫描工作目录，再进入预览")
        scheduled_busy = self._scheduled_busy_message("进入预览")
        if scheduled_busy:
            reject(scheduled_busy)
        if self._device_busy():
            reject("扫描或任务正在进行，请等待结束后再进入预览")
        if mode not in MODE_PREVIEW_TITLES:
            reject(f"不支持的操作模式 · {mode}")
        try:
            raw_target = Path(path)
        except TypeError:
            reject("目标仓库路径无效")
        try:
            target = raw_target.resolve() if raw_target.exists() else raw_target
        except OSError:
            target = raw_target
        if not target.exists() or not target.is_dir():
            reject("目标仓库目录不存在或不是目录，可能已被移动或删除，请重新扫描工作区")
        if target in self.ignored:
            reject("目标仓库已被忽略，请先在「已忽略」中恢复显示并重新扫描")
        if linked(target) or inside_worktree(target):
            reject("目标仓库是链接目录或关联工作树，不支持进入预览")
        if target not in self.rows:
            reject("目标仓库不在当前列表，请重新扫描工作区后再操作（未自动修改主表）")
        if target not in self.repos:
            state = self.row_states.get(target)
            detail = str(state) if state is not None else "请先处理状态或重新扫描"
            reject(f"目标仓库当前未就绪，无法进入预览：{detail}")
        try:
            repo = inspect(target)
        except (MergeConflict, MergePending, Stop, OSError) as exc:
            reject(f"目标仓库当前未就绪，无法进入预览：{exc}")
        entry = self._catalog_entry_for(target)
        if entry is not None and not manifest.same_remote(repo.url, entry.url):
            reject("目标仓库地址与地址清单不匹配，请先重新扫描并核对")
        row = self.rows.get(target)
        if row is not None and 0 <= row < self.table.rowCount():
            self.table.selectRow(row)
            item = self.table.item(row, 0)
            if item is not None:
                self.table.scrollToItem(item)
        self.log(
            f"【{self.name(target)}】从多设备状态总览进入预览 · "
            f"模式 {MODE_OPERATIONS.get(mode, mode)}")
        self.operate_mode(mode, paths=[target], repo_states={target: repo})

    def closeEvent(self, event):
        if self.worker or self.download_worker:
            event.ignore()
            self.warn("任务仍在执行，请等待结束后关闭")
            return
        engine = getattr(self, "scheduled_engine", None)
        if engine is not None and engine.is_busy():
            event.ignore()
            self.warn("定时同步正在执行，请等待完成后退出")
            return
        tick_workers = list(getattr(self, "_scheduled_tick_workers", set()) or ())
        tick_worker = getattr(self, "scheduled_tick_worker", None)
        if tick_worker is not None and tick_worker not in tick_workers:
            tick_workers.append(tick_worker)
        run_worker = getattr(self, "scheduled_run_worker", None)
        if tick_workers or (run_worker is not None and run_worker.isRunning()):
            event.ignore()
            self.warn("定时同步正在检查或执行，请等待完成后退出")
            return
        dsh_dlg = getattr(self, "_dsh_pack_dialog", None)
        if dsh_dlg is not None:
            event.ignore()
            self.warn("DSH 配置打包与同步窗口仍打开，请先关闭该窗口后再退出")
            return
        dlg = self.device_dialog
        if dlg is not None and dlg.view.has_pending_workers:
            dlg.close()
            timer = getattr(self, "scheduled_tick_timer", None)
            if timer is not None and timer.isActive():
                timer.stop()
                self._scheduled_timer_paused_for_close = True
            if not self._close_after_device_refresh:
                self._close_after_device_refresh = True
                self.summary.setText("多设备状态刷新仍在进行，完成后将自动关闭…")
                self.log("关闭已延迟：正在等待多设备状态后台刷新结束，界面仍可响应")
            event.ignore()
            return
        if dlg is not None:
            dlg.close()
            if dlg.isVisible() or dlg.view.has_pending_workers:
                event.ignore()
                return
        timer = getattr(self, "scheduled_tick_timer", None)
        if timer is not None:
            timer.stop()
        if engine is not None:
            engine.stop()
        if getattr(self, "scheduled_dialog", None) is not None:
            dialog = self.scheduled_dialog
            self.scheduled_dialog = None
            dialog.close()
        if self.update_worker and self.update_worker.isRunning():
            self.update_worker.wait(3000)
        if self._catalog_save_timer.isActive():
            self._catalog_save_timer.stop()
        self._save_catalog_layout()
        self._close_after_device_refresh = False
        self._scheduled_timer_paused_for_close = False
        event.accept()

    @_manual_guard("修改工作区范围")
    def invalidate(self):
        dlg = self.device_dialog
        if dlg is not None:
            active = (dlg.view.is_loading or dlg.view.has_pending_workers
                      or dlg._close_pending or dlg.view._closing)
            if active:
                dlg.cancel_refresh(wait_close=not dlg.isVisible())
        if self.scan_token is not None:
            self.cancel_scan()
            return
        self._workspace_epoch += 1
        self.scan_ready = False
        self.root = None
        self.rows.clear()
        self.folders.clear()
        self.catalog_bar.hide()
        self.match_action.setVisible(True)
        self.restore_action.setEnabled(False)
        self.reset_catalog_action.setEnabled(False)
        self.book = None
        self.missing.clear()
        self.catalog_rows.clear()
        self.catalog_overrides.clear()
        self.row_states.clear()
        self.worktrees.clear()
        self.boundaries.clear()
        self.ignored.clear()
        self.extras.clear()
        self.extra_owners.clear()
        self.update_ignored()
        self.repos.clear()
        self.table.setRowCount(0)
        self.summary.setText("请重新扫描工作目录")
        self._relayout_catalog_rows()
        self._schedule_catalog_layout()

    def ignored_key(self):
        return "ignored_v1/" + hashlib.sha256(str(self.root).encode()).hexdigest()

    def extra_key(self):
        return "extra_v1/" + hashlib.sha256(str(self.root).encode()).hexdigest()

    def catalog_key(self):
        return "catalog_file_v1/" + hashlib.sha256(str(self.root).encode()).hexdigest()

    def catalog_file(self):
        if not self.root:
            return None
        custom = self.settings.value(self.catalog_key(), "")
        return Path(custom) if custom else self.root / catalog.FILENAME

    def has_custom_catalog(self):
        return bool(self.root and self.settings.value(self.catalog_key(), ""))

    @_manual_guard("切换地址清单")
    def choose_catalog_file(self):
        if not self.root:
            return self.warn("请先选择并扫描工作目录")
        if self._reject_if_range_busy("切换地址清单"):
            return
        current = self.catalog_file()
        raw = QFileDialog.getOpenFileName(
            self, "选择地址清单 JSON", str(current.parent if current else self.root), "JSON (*.json)")[0]
        if not raw:
            return
        chosen = Path(raw).resolve()
        try:
            book = catalog.load(chosen)
            if book is None:
                raise Stop("所选清单文件不存在")
        except (Stop, OSError, ValueError) as exc:
            return self.warn(f"地址清单无效 · {exc}")
        self.settings.setValue(self.catalog_key(), str(chosen))
        self.settings.sync()
        self.reset_catalog_action.setEnabled(True)
        self.log(f"已切换地址清单位置 · {chosen}")
        self.rescan(unchecked=set(self.rows).difference(self.selected()))

    @_manual_guard("恢复默认地址清单")
    def reset_catalog_file(self):
        if not self.root:
            return
        if self._reject_if_range_busy("恢复默认地址清单"):
            return
        self.settings.remove(self.catalog_key())
        self.settings.sync()
        self.reset_catalog_action.setEnabled(False)
        self.log(f"已恢复默认地址清单位置 · {self.root / catalog.FILENAME}")
        self.rescan(unchecked=set(self.rows).difference(self.selected()))

    @_manual_guard("保存外部目录设置")
    def save_extras(self):
        if self._reject_if_range_busy("保存外部目录设置"):
            return
        self.settings.setValue(self.extra_key(), json.dumps(sorted(map(str, self.extras))))
        self.settings.sync()
        self.rescan(unchecked=set(self.rows).difference(self.selected()))

    @_manual_guard("移除外部目录")
    def remove_extra(self, path):
        if not self.root:
            return
        if self._reject_if_range_busy("移除外部目录"):
            return
        self.log(f"【{self.name(path)}】已从当前列表移除，磁盘文件保留")
        self.extras.discard(path)
        if self.book and any(e.location == "external" and e.target(self.root) == path for e in self.book.entries):
            self.ignored.add(path)
            self.settings.setValue(self.ignored_key(), json.dumps(sorted(map(str, self.ignored))))
            self.settings.sync()
        self.save_extras()

    def install_remove(self, row, path):
        remove = button("移除", lambda checked=False, p=path: self.remove_extra(p))
        remove.setObjectName("row_btn")
        remove.setToolTip("仅从当前列表移除该外部目录项目，磁盘文件和 Git 历史保留")
        self.table.setCellWidget(row, 5, remove)

    def update_ignored(self):
        count = len(self.ignored)
        self.ignored_button.setText(f"已忽略 ({count})")
        self.ignored_button.setEnabled(bool(count))
        self.ignored_action.setText(f"已忽略项目 ({count})")
        self.ignored_action.setEnabled(bool(count))

    @_manual_guard("保存忽略设置")
    def save_ignored(self):
        if self._reject_if_range_busy("保存忽略设置"):
            return
        self.settings.setValue(self.ignored_key(), json.dumps(sorted(map(str, self.ignored))))
        self.settings.sync()
        self.rescan(unchecked=set(self.rows).difference(self.selected()))

    @_manual_guard("忽略仓库")
    def ignore_project(self, path):
        if not self.root:
            return
        if self._reject_if_range_busy("忽略仓库"):
            return
        self.log(f"【{self.name(path)}】已从本机列表忽略，可在「已忽略」中恢复")
        self.ignored.add(path)
        self.save_ignored()

    @_manual_guard("恢复已忽略仓库")
    def manage_ignored(self):
        if not self.root:
            return self.warn("请先选择并扫描工作目录")
        if self._reject_if_range_busy("恢复已忽略仓库"):
            return
        restored = project_ui.ignored_projects(self, sorted(self.ignored))
        if restored:
            self.ignored.difference_update(restored)
            self.save_ignored()

    def install_ignore(self, row, path):
        hide = button("忽略", lambda: self.ignore_project(path))
        hide.setObjectName("row_btn")
        hide.setToolTip("仅从本机当前列表隐藏，可恢复。文件和清单记录保留。")
        self.table.setCellWidget(row, 5, hide)

    def _eligible_for_rules(self, path):
        if not self.root:
            return False
        sibling = self.root.parent / catalog.SIBLING
        return (
            path != self.root
            and path.is_relative_to(self.root)
            and path != sibling
            and path not in self.ignored
            and path not in self.extra_owners
            and path not in self.worktrees
            and not linked(path)
            and not inside_worktree(path)
        )

    def install_row_actions(self, row, path, ext_owner=None):
        box = QWidget()
        layout = QHBoxLayout(box)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(4)
        rescan_btn = QPushButton("重扫")
        rescan_btn.setObjectName("row_btn")
        rescan_btn.setToolTip("单独重新扫描此仓库，不改变其他行的勾选状态")
        rescan_btn.clicked.connect(lambda _=False, p=path: self.rescan_single(p))
        more_btn = QPushButton("⋯")
        more_btn.setObjectName("row_btn")
        more_btn.setFixedWidth(30)
        more_btn.setToolTip("更多操作")
        menu = QMenu(more_btn)

        def populate():
            menu.clear()
            self._populate_row_menu(menu, "repo", path, ext_owner=ext_owner)

        menu.aboutToShow.connect(populate)
        more_btn.setMenu(menu)
        layout.addWidget(rescan_btn)
        layout.addWidget(more_btn)
        self.table.setCellWidget(row, 5, box)

    def _file_manager_label(self):
        if os.name == "nt":
            return "在资源管理器中显示"
        if sys.platform == "darwin":
            return "在 Finder 中显示"
        return "在文件管理器中打开"

    def _row_target(self, row):
        for path, r in self.rows.items():
            if r == row:
                return "repo", path, self.extra_owners.get(path)
        for path, r in self.folders.items():
            if r == row:
                return "folder", path, self.extra_owners.get(path)
        for key, r in self.catalog_rows.items():
            if r == row:
                return "catalog", key, None
        return None, None, None

    def _populate_row_menu(self, menu, kind, key, *, ext_owner=None):
        local_path = key if isinstance(key, Path) else None
        full_path = self._row_target_path(kind, key)
        can_open = bool(local_path and local_path.is_dir() and not linked(local_path))

        fm_action = menu.addAction(
            self._file_manager_label(),
            lambda _=False, p=local_path: self.open_file_manager_for(p),
        )
        fm_action.setEnabled(can_open)

        code_action = menu.addAction(
            "在 VS Code 中打开",
            lambda _=False, p=local_path: self.open_vscode_for(p),
        )
        code_action.setEnabled(can_open)

        copy_action = menu.addAction(
            "复制完整路径",
            lambda _=False, p=full_path: self.copy_path_for(p),
        )
        copy_action.setEnabled(full_path is not None)

        if kind == "repo" and local_path is not None:
            menu.addSeparator()
            ready = bool(self.root and local_path in self.repos)
            snap_action = menu.addAction(
                "保存此仓快照",
                lambda _=False, p=local_path: self.snapshot_single(p),
            )
            snap_action.setEnabled(ready)
            sync_snap_action = menu.addAction(
                "保存此仓快照并同步",
                lambda _=False, p=local_path: self.sync_with_snapshot_single(p),
            )
            sync_snap_action.setEnabled(ready)
            menu.addAction("重新扫描此仓库", lambda _=False, p=local_path: self.rescan_single(p))
            state = self.row_states.get(local_path)
            if isinstance(state, MergePending):
                menu.addAction("完成合并（提交）", lambda _=False, p=local_path: self.finish_merge_for(p))
                menu.addAction("放弃合并（保留改动）", lambda _=False, p=local_path: self.abort_merge_for(p))
            elif isinstance(state, MergeConflict):
                menu.addAction("放弃合并（保留改动）", lambda _=False, p=local_path: self.abort_merge_for(p))
            if self._eligible_for_rules(local_path):
                menu.addAction("编辑此仓规则…", lambda _=False, p=local_path: self.edit_rules(initial_path=p))
            menu.addSeparator()
            if ext_owner:
                menu.addAction("从列表移除", lambda _=False, p=ext_owner: self.remove_extra(p))
            else:
                menu.addAction("忽略（本机隐藏）", lambda _=False, p=local_path: self.ignore_project(p))
        elif kind == "folder" and local_path is not None:
            menu.addSeparator()
            menu.addAction(
                "项目建仓…",
                lambda _=False, p=local_path, ext=bool(ext_owner): self.setup_project(p, allow_external=ext),
            )
            menu.addSeparator()
            if ext_owner:
                menu.addAction("从列表移除", lambda _=False, p=ext_owner: self.remove_extra(p))
            else:
                menu.addAction("忽略（本机隐藏）", lambda _=False, p=local_path: self.ignore_project(p))
        elif kind == "catalog":
            entry = self.missing.get(key)
            if entry is not None and self.book is not None:
                menu.addSeparator()
                menu.addAction(
                    "克隆此仓库…",
                    lambda _=False, b=self.book, e=entry: self.choose_restore(b, [e], single=True),
                )
            if local_path is not None:
                menu.addSeparator()
                menu.addAction("忽略（本机隐藏）", lambda _=False, p=local_path: self.ignore_project(p))

    def _build_row_menu(self, row):
        kind, key, ext_owner = self._row_target(row)
        if kind is None:
            return None
        menu = QMenu(self.table)
        self._populate_row_menu(menu, kind, key, ext_owner=ext_owner)
        return menu

    def show_row_context_menu(self, pos):
        if self.busy:
            return
        row = self.table.indexAt(pos).row()
        if row < 0:
            return
        menu = self._build_row_menu(row)
        if menu is None:
            return
        menu.exec(self.table.viewport().mapToGlobal(pos))
        menu.deleteLater()

    def open_file_manager_for(self, path):
        if path is None:
            return
        repo_name = self.name(path) if self.root else path.name
        try:
            open_in_file_manager(path)
            self.log(f"【{repo_name}】已在文件管理器中打开 · {path}")
        except Stop as exc:
            self.log(f"【{repo_name}】打开文件管理器失败 · {exc}")
            self.warn(exc)

    def copy_path_for(self, path):
        if path is None:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(str(path))
        repo_name = self.name(path) if self.root else path.name
        self.log(f"【{repo_name}】已复制完整路径 · {path}")

    def open_vscode_for(self, path):
        repo_name = self.name(path) if self.root else path.name
        try:
            open_in_vscode(path)
            self.log(f"【{repo_name}】已在 VS Code 中打开目录 · {path}")
        except Stop as exc:
            self.log(f"【{repo_name}】打开 VS Code 失败 · {exc}")
            self.warn(exc)

    @_manual_guard("完成合并")
    def finish_merge_for(self, path):
        if self.worker or not self.root:
            return
        repo_name = self.name(path)
        ans = QMessageBox.question(
            self,
            "确认完成合并",
            f"确定完成【{repo_name}】的合并提交吗？\n\n"
            "将检查无未解决冲突且无残留冲突标记，然后以现有 MERGE_MSG 提交。",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Yes,
        )
        if ans != QMessageBox.Yes:
            return
        try:
            head = finish_merge(path)
        except (Stop, OSError) as exc:
            self.log(f"【{repo_name}】完成合并失败 · {exc}")
            self.warn(exc)
            return
        self.log(f"【{repo_name}】已完成合并提交 · {head[:8]}")
        self.rescan_single(path)
    @_manual_guard("放弃合并")
    def abort_merge_for(self, path):
        if self.worker or not self.root:
            return
        repo_name = self.name(path)
        ans = QMessageBox.question(
            self,
            "确认放弃合并",
            f"确定放弃【{repo_name}】本次合并吗？\n\n"
            "将回到合并前本地提交（保留拉取前快照、未跟踪文件与已忽略文件），"
            "并在执行前把冲突及已修改文件备份到 .git/reporelay-merge-backup-… 目录，"
            "同时保留非冲突文件的未提交改动。",
            QMessageBox.Yes | QMessageBox.Cancel,
            QMessageBox.Cancel,
        )
        if ans != QMessageBox.Yes:
            return
        try:
            res = safe_abort_merge(path)
        except (Stop, OSError) as exc:
            self.log(f"【{repo_name}】放弃合并失败 · {exc}")
            self.warn(exc)
            return
        notes = [f"已放弃合并，回到本地提交 {res.head[:8]}"]
        if res.restored:
            notes.append(f"已保留非冲突未提交改动 {len(res.restored)} 项")
        if res.backup_dir is not None:
            notes.append(f"备份位置：{res.backup_dir}")
        self.log(f"【{repo_name}】{' · '.join(notes)}")
        self.rescan_single(path)
    def _catalog_entry_for(self, path):
        if not self.book:
            return None
        for entry in self.book.entries:
            if entry.target(self.root, self.catalog_overrides) == path:
                return entry
        return None

    def _refresh_catalog_summary(self):
        if not self.book:
            return
        active_file = self.catalog_file()
        display_file = active_file.name if active_file else catalog.FILENAME
        if self.has_custom_catalog():
            display_file += "（自定义）"
        matched, conflicts = 0, 0
        for entry in self.book.entries:
            p = entry.target(self.root, self.catalog_overrides)
            if p is not None and p in self.ignored:
                continue
            if p is not None and any(p == wt or wt in p.parents for wt in self.worktrees):
                continue
            if p is not None and p in self.rows:
                if p in self.repos and manifest.same_remote(self.repos[p].url, entry.url):
                    matched += 1
                else:
                    conflicts += 1
            elif p is not None and (p if p is not None else entry) not in self.missing:
                cell = self.table.item(self.catalog_rows[p], 4) if p in self.catalog_rows else None
                if cell and cell.text().startswith("需要核对"):
                    conflicts += 1
                elif cell and cell.text() == catalog.MATCH:
                    matched += 1
        self.catalog_label.setText(
            f"{display_file}   ·   已关联 {matched}   ·   本地缺失 {len(self.missing)}   ·   需核对 {conflicts}"
        )

    @_manual_guard("单仓重扫")
    def rescan_single(self, path):
        if self.worker or not self.root:
            if self.worker:
                self.warn("任务仍在执行，请等待结束后再单独重扫")
            return
        if path not in self.rows:
            return
        row = self.rows[path]
        ext_owner = self.extra_owners.get(path)
        prev_item = self.table.item(row, 0)
        was_checkable = bool(prev_item and (prev_item.flags() & Qt.ItemIsUserCheckable))
        prev_checked = prev_item.checkState() if was_checkable else Qt.Checked
        try:
            value = inspect(path)
        except Exception as exc:
            value = exc

        error = isinstance(value, Exception)
        self.row_states[path] = value
        self.table.blockSignals(True)
        try:
            if not error:
                self.table.removeCellWidget(row, 1)
                entry = self._catalog_entry_for(path)
                self.table.item(row, 1).setText(value.branch)
                self.table.item(row, 2).setText(value.remote + "/" + value.target)
                if entry is not None and not manifest.same_remote(value.url, entry.url):
                    self.repos.pop(path, None)
                    self.row_states[path] = Stop("仓库地址不匹配")
                    item0 = self.table.item(row, 0)
                    item0.setCheckState(Qt.Unchecked)
                    item0.setFlags(Qt.ItemIsEnabled)
                    self.table.removeCellWidget(row, 3)
                    self.table.item(row, 3).setText(entry.slug.split("/", 1)[0])
                    status_text = "需要核对 · 仓库地址不匹配"
                    cell4 = self.table.item(row, 4)
                    cell4.setText(status_text)
                    cell4.setToolTip(f"{status_text} · {entry.url}")
                    cell4.setForeground(Qt.darkRed)
                else:
                    self.repos[path] = value
                    item0 = self.table.item(row, 0)
                    item0.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
                    item0.setCheckState(prev_checked if was_checkable else Qt.Checked)
                    self.install_menu(value)
                    status_text = "已关联 · 就绪" if entry is not None else "就绪"
                    cell4 = self.table.item(row, 4)
                    cell4.setText(status_text)
                    cell4.setToolTip(entry.slug if entry is not None else status_text)
                    cell4.setForeground(Qt.darkGreen)
            else:
                self.repos.pop(path, None)
                item0 = self.table.item(row, 0)
                item0.setCheckState(Qt.Unchecked)
                item0.setFlags(Qt.ItemIsEnabled)
                self.table.removeCellWidget(row, 3)
                self.table.item(row, 3).setText("—")
                self.table.item(row, 2).setText("—")
                if isinstance(value, NoRemote):
                    self.table.item(row, 1).setText("—")
                    bind = button("绑定并发布", lambda checked=False, p=path, ext=bool(ext_owner):
                                  self.setup_project(p, default_mode=1, allow_external=ext))
                    bind.setToolTip("绑定到 GitHub 账号并创建私有或公开仓库后发布")
                    self.table.setCellWidget(row, 1, bind)
                else:
                    self.table.removeCellWidget(row, 1)
                    self.table.item(row, 1).setText("—")
                if isinstance(value, (MergeConflict, MergePending)):
                    status_text = "已暂停 · " + str(value)
                else:
                    status_text = "跳过 · " + str(value)
                cell4 = self.table.item(row, 4)
                cell4.setText(status_text.replace("\n", " "))
                cell4.setToolTip(status_text)
                cell4.setForeground(Qt.darkRed)
        finally:
            self.table.blockSignals(False)

        self._refresh_catalog_summary()
        self.count()
        self.log(f"【{self.name(path)}】单仓重扫 · {self.table.item(row, 4).text()}")
        self._refresh_device_status_if_open()
    @_manual_guard("选择工作目录")
    def choose_root(self):
        if self._reject_if_range_busy("选择工作目录"):
            return
        path = QFileDialog.getExistingDirectory(self, "选择工作目录", self.folder.text())
        if path:
            self.folder.setText(path)
            self.rescan()

    def choose_key(self):
        key = QFileDialog.getOpenFileName(self, "选择 SSH 私钥", str(Path.home() / ".ssh"))[0]
        if key:
            self.key.setText(key)

    def default_key(self, text):
        if "PRIVATE KEY-----" in text or "\n" in text or "\r" in text:
            self.key.setText(self.accounts.legacy)
            self.warn("请通过文件选择器指定私钥路径，不要粘贴私钥内容")
            return
        self.accounts.legacy = text.strip()
        self.accounts.save()
        self.refresh_keys()

    def key_wizard(self):
        dlg = KeyWizard(self, Worker)
        dlg.exec()
        dlg.deleteLater()
        if dlg.saved:
            self.manage.setText(f"管理账号 ({len(self.accounts.logins)})")
            self.refresh_keys()

    @_manual_guard("DSH 配置打包与同步")
    def open_dsh_pack(self):
        if self.worker or self.download_worker:
            return self.warn("任务仍在执行，请等待结束后再打开 DSH 配置工具")
        default_sync = (self.root / "dsh-config") if self.root else None
        dlg = dsh_pack_ui.DshPackDialog(self, Worker, default_sync_dir=default_sync)
        self._dsh_pack_dialog = dlg
        try:
            dlg.exec()
            if dlg.last_result is not None:
                kind, res = dlg.last_result
                if kind == "export":
                    self.log(f"DSH 配置导出完成 · 非密钥 {res.file_count} 项 · 密钥包 {'已生成' if res.secrets_zip else '未生成'}")
                else:
                    self.log(f"DSH 配置导入完成 · 恢复 {res.restored_count} 项 · 保留已有密钥 {len(res.kept_secrets)} 项")
        finally:
            if self._dsh_pack_dialog is dlg:
                self._dsh_pack_dialog = None
            dlg.deleteLater()

    @_manual_guard("清理工作树")
    def open_worktree_clean(self):
        if self.worker or self.download_worker:
            return self.warn("任务仍在执行，请等待结束后再清理工作树")
        if not self.root:
            return self.warn("请先选择并扫描工作目录")
        candidates = [*self.repos.keys(), *self.boundaries, self.root]
        dlg = worktree_ui.WorktreeCleanDialog(self, Worker, candidates)
        dlg.exec()
        changed = dlg.changed
        dlg.deleteLater()
        if changed:
            self.log("已完成工作树清理，正在重新扫描工作区…")
            self.rescan(unchecked=set(self.rows).difference(self.selected()))
    def manage_keys(self):
        if project_ui.edit_accounts(self):
            self.manage.setText(f"管理账号 ({len(self.accounts.logins)})")
            self.refresh_keys()

    def refresh_keys(self):
        for repo in self.repos.values():
            self.install_menu(repo)
        for path, entry in self.missing.items():
            self.install_account(self.catalog_rows[path], path if isinstance(path, Path) else self.root, entry.url)

    def install_menu(self, repo):
        self.install_account(self.rows[repo.path], repo.path, repo.url)

    def install_account(self, row, path, url):
        menu = project_ui.account_menu(self.accounts, path, url)
        menu.currentIndexChanged.connect(
            lambda: self.accounts.bind(path, url, menu.currentData()))
        self.table.setCellWidget(row, 3, menu)

    def selected(self):
        return [p for p, i in self.rows.items() if p in self.repos and
                self.table.item(i, 0).checkState() == Qt.Checked]

    def select(self, yes):
        for p in self.repos:
            self.table.item(self.rows[p], 0).setCheckState(Qt.Checked if yes else Qt.Unchecked)

    def count(self):
        if not self.worker and self.root:
            extra = f"   ·   {len(self.folders)} 个非仓库目录" if self.folders else ""
            self.summary.setText(f"{len(self.rows)} 个仓库   ·   已选 {len(self.selected())} 个" + extra)

    def name(self, path):
        if path == self.root.parent / catalog.SIBLING and path != self.root:
            return "同级 / " + path.name
        if not path.is_relative_to(self.root):
            return f"外部 / {path.name}"
        rel = path.relative_to(self.root).as_posix()
        return "根仓库  /" if rel == "." else rel

    def log(self, text):
        self.details.moveCursor(QTextCursor.End)
        self.details.insertPlainText(text + "\n")
        self.details.ensureCursorVisible()

    def start(self, title, task, total=0, after=None, preview_events=None,
              result_mode=None, batch_target=None):
        self.title = title
        self.events = {}
        self.preview_events = dict(preview_events or {})
        self.result_mode = result_mode
        self.batch_target = batch_target
        self.after = after
        self.summary.setText(title + "…")
        self.set_busy(True)
        self.progress.setRange(0, total)
        self.progress.setValue(0)
        self.worker = Worker(task)
        if self.scan_token is None:
            self.worker.item.connect(self.result)
            self.worker.finished.connect(self.finish)
        else:
            self.worker.finished.connect(self.scan_finished)
        self.worker.start()

    def add_folder(self, folder):
        path = folder.path
        row = self.table.rowCount()
        self.folders[path] = row
        self.table.insertRow(row)
        external = path in self.extra_owners
        if external:
            state_text = "外部目录 · 非仓库"
        else:
            state = "Git 已忽略" if folder.ignored else "新目录已跳过"
            state_text = f"{state} · 非仓库"
        for col, text in enumerate([self.name(path), "—", "—", "", state_text]):
            item = QTableWidgetItem(text)
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
            item.setToolTip(str(path) if col == 0 else text)
            self.table.setItem(row, col, item)
        create = button("项目建仓", lambda checked=False, p=path, ext=external: self.setup_project(p, allow_external=ext))
        create.setToolTip("将此目录作为独立仓库管理" if external else "将此目录作为独立仓库管理，根仓库不提交其中的文件")
        self.table.setCellWidget(row, 1, create)
        if external:
            self.install_remove(row, self.extra_owners[path])
        else:
            self.install_ignore(row, path)

    def result(self, path, value):
        if isinstance(value, LocalFolder):
            self.add_folder(value)
            return
        if path is None:
            self.log(str(value))
            return
        self.events[path] = value
        error = isinstance(value, Exception)
        if self.title == "扫描":
            row = self.table.rowCount()
            self.rows[path] = row
            self.table.insertRow(row)
            ext_owner = self.extra_owners.get(path)
            values = [self.name(path), "—", "—", "—", "就绪"]
            if not error:
                self.repos[path] = value
                values[1:3] = [value.branch, value.remote + "/" + value.target]
            self.row_states[path] = value
            for col, text in enumerate(values):
                item = QTableWidgetItem(text)
                item.setToolTip(str(path) if col == 0 else text)
                if col == 0:
                    if error:
                        item.setFlags(Qt.ItemIsEnabled)
                    else:
                        item.setCheckState(Qt.Checked)
                self.table.setItem(row, col, item)
            self.install_row_actions(row, path, ext_owner=ext_owner)
            if not error:
                self.install_menu(value)
            elif isinstance(value, NoRemote):
                bind = button("绑定并发布", lambda checked=False, p=path, ext=bool(ext_owner):
                              self.setup_project(p, default_mode=1, allow_external=ext))
                bind.setToolTip("绑定到 GitHub 账号并创建私有或公开仓库后发布")
                self.table.setCellWidget(row, 1, bind)
        if isinstance(value, (MergeConflict, MergePending)):
            status = "已暂停 · " + str(value)
        elif error:
            status = ("跳过 · " if self.title == "扫描" else "未完成 · ") + str(value)
        elif isinstance(value, LargeFilePause):
            status = str(value)
        elif self.title == "快照预览":
            status = (f"待保存 {len(value.changes)} 项 · 排除 {len(value.skipped)} 项"
                      if value.changes else f"无本地改动 · 排除 {len(value.skipped)} 项")
        elif self.title == "同步预览":
            if not (value.ahead or value.behind):
                state = "已是最新" if value.repo.head else "空仓库"
                status = f"{state} · 有未保存改动" if value.dirty else state
            else:
                status = f"待推 {value.ahead} · 待拉 {value.behind}" + (
                    " · 有未保存改动" if value.dirty else "")
        elif self.title in ("预览", "同步快照预览"):
            status = f"待提交 {len(value.changes)} 项 · 待推 {value.ahead} · 待拉 {value.behind} · 排除 {len(value.skipped)} 项"
            if self.title == "同步快照预览" and not (value.changes or value.ahead or value.behind):
                state = "已是最新" if value.repo.head else "空仓库"
                status = f"{state} · 排除 {len(value.skipped)} 项"
        elif self.title == "扫描":
            return
        else:
            status = str(value)
        if path in self.rows:
            cell = self.table.item(self.rows[path], 4)
            cell.setText(status.replace("\n", " "))
            cell.setToolTip(status)
            cell.setForeground(Qt.darkRed if error or isinstance(value, LargeFilePause) else Qt.darkGreen)
        self.log(f"【{self.name(path)}】{status}")
        self.progress.setValue(len(self.events))
        self.summary.setText(f"{self.title} · 已处理 {len(self.events)} 个")

    def large_file_pauses(self):
        events = self.preview_events or self.events
        count = sum(isinstance(v, LargeFilePause) for v in events.values())
        return count, f"（大文件暂停 {count} 个）" if count else ""

    def batch_counts(self):
        preview_failed = sum(isinstance(v, Exception) for v in self.preview_events.values())
        execution_failed = sum(isinstance(v, Exception) for v in self.events.values())
        total = len(set(self.events) | set(self.preview_events)) if self.preview_events else len(self.events)
        return total, preview_failed, execution_failed

    def _publish_batch_result(self, batch):
        self.batch_result = batch
        self.result_center.set_batch(batch)

    def update_batch_item(self, item):
        if self.batch_result is None:
            batch = BatchResult(operation=item.operation, mode=item.mode, root=self.root)
            batch.replace_item(item)
            self._publish_batch_result(batch)
            return batch
        self.batch_result.replace_item(item)
        self.result_center.set_batch(self.batch_result)
        return self.batch_result

    def _build_batch_result(self, mode, preview_events=None, execution_events=None, *,
                            status="completed", message="", planned_paths=None):
        preview_events = dict(preview_events or {})
        execution_events = dict(execution_events or {})
        planned = set(planned_paths or ())
        paths = list(dict.fromkeys([*preview_events, *execution_events]))
        items = []
        for path in paths:
            items.append(_make_repo_result(
                self.name(path), path, mode,
                preview_events.get(path), has_preview=path in preview_events,
                execution=execution_events.get(path), has_execution=path in execution_events,
                status=status, message=message, planned=path in planned))
        items.sort(key=lambda item: (
            RESULT_CATEGORIES.index(item.category) if item.category in RESULT_CATEGORIES else 99,
            item.name, str(item.path)))
        return BatchResult(operation=MODE_OPERATIONS.get(mode, mode), mode=mode,
                           status=status, message=message, items=items, root=self.root)

    def _finish_preview_only_result(self, mode, batch_target, *, status, message, planned_paths=None):
        if batch_target is not None and status == "cancelled":
            return
        batch = self._build_batch_result(
            mode, dict(self.events), {}, status=status, message=message, planned_paths=planned_paths)
        if batch_target is not None:
            for item in batch.items:
                batch_target.replace_item(item)
            self.batch_result = batch_target
            self.result_center.set_batch(batch_target)
            return
        self._publish_batch_result(batch)

    def finish(self):
        error = self.worker.error
        self.worker.deleteLater()
        self.worker = None
        self.set_busy(False)
        self.progress.setRange(0, 1)
        self.progress.setValue(1)
        self.count()
        if error:
            self._refresh_device_status_if_open()
            self.log(f"{self.title}未完成 · {error}")
            self.warn(error)
            return
        total, preview_failed, execution_failed = self.batch_counts()
        failed = preview_failed + execution_failed
        if self.events or self.preview_events or self.title == "扫描":
            note = (f"（预览失败 {preview_failed} 个，执行失败 {execution_failed} 个）"
                    if self.preview_events and failed else "")
            paused, pause_note = self.large_file_pauses()
            self.log(f"{self.title}结束 · 共 {total} 个仓库，未完成 {failed + paused} 个{note}{pause_note}")
        if self.result_mode and self.title not in PREVIEW_MODES:
            batch = self._build_batch_result(
                self.result_mode, self.preview_events, self.events, status="completed")
            if self.batch_target is not None:
                for item in batch.items:
                    self.batch_target.replace_item(item)
                self.batch_result = self.batch_target
                self.result_center.set_batch(self.batch_target)
            else:
                self._publish_batch_result(batch)
        if self.after:
            self.after()
        if self.title == "扫描":
            self._relayout_catalog_rows()
            self._apply_catalog_layout()
        if self.title in ("扫描", "保存快照", "推送", "同步", "拉取"):
            self._refresh_device_status_if_open()

    def cancel_scan(self):
        self.next_scan = None
        if self.scan_token is not None:
            self.scan_token.set()
            self.summary.setText("正在取消扫描…")

    def scan_finished(self):
        self.scan_complete = True

    def lock_scan_row(self, row):
        for col in (1, 3, 5):
            widget = self.table.cellWidget(row, col)
            if widget:
                widget.setEnabled(False)
                self.scan_widgets.append(widget)

    def drain_scan(self, token):
        if token is not self.scan_token:
            return
        deadline = time.perf_counter() + .006
        while not token.is_set():
            if self.scan_queue:
                path, value, owner = self.scan_queue.popleft()
                if owner:
                    self.extra_owners[path] = owner
                row = self.table.rowCount()
                self.result(path, value)
                if row < self.table.rowCount():
                    self.lock_scan_row(row)
            elif self.scan_complete:
                if self.worker.error or next(self.scan_tail, None) is None:
                    break
            else:
                break
            if time.perf_counter() >= deadline:
                QTimer.singleShot(0, lambda: self.drain_scan(token))
                return
        if not self.scan_complete:
            QTimer.singleShot(2, lambda: self.drain_scan(token))
            return
        self.scan_queue.clear()
        self.scan_tail = None
        self.set_busy(False)
        self.scan_token = None
        if token.is_set() or self.worker.error:
            self.scan_widgets.clear()
            self.invalidate()
            self.events.clear()
            if token.is_set():
                self.worker.error = None
                self.worker.deleteLater()
                self.worker = None
                self.progress.setRange(0, 1)
                self.summary.setText("已取消扫描，请重新扫描")
                if self.next_scan:
                    self.rescan(**self.next_scan)
                else:
                    self._refresh_device_status_if_open()
                return
        else:
            for widget in self.scan_widgets:
                widget.setEnabled(True)
            self.scan_widgets.clear()
        self.finish()

    @_manual_guard("扫描工作区")
    def rescan(self, *, unchecked=(), full=False):
        if self.scan_token is not None:
            self.cancel_scan()
            self.next_scan = dict(unchecked=unchecked, full=full)
            return
        if self.worker:
            return
        self.invalidate()
        raw = self.folder.text()
        if not raw or not Path(raw).is_dir():
            self.warn("请选择已存在的目录")
            return
        self.root = Path(raw).resolve()
        self._folder_accepted_text = str(self.root)
        self.settings.setValue("root", str(self.root))
        if self.batch_result is not None and self.batch_result.root != self.root:
            self.batch_result = None
            self.result_center.set_batch(None)
        self.ignored = {Path(p) for p in json.loads(self.settings.value(self.ignored_key(), "[]"))}
        self.extras = {Path(p) for p in json.loads(self.settings.value(self.extra_key(), "[]"))
                       if not Path(p).is_relative_to(self.root) and not self.root.is_relative_to(Path(p))}
        custom_catalog = self.has_custom_catalog()
        target_catalog = self.catalog_file()
        self.reset_catalog_action.setEnabled(custom_catalog)
        self.update_ignored()
        reports = []
        root, ignored, extra_paths = self.root, self.ignored.copy(), self.extras.copy()
        scope = (root, ignored, extra_paths, target_catalog)
        previous = {} if full or scope != self.scan_scope else self.scan_entries
        token = self.scan_token = Event()
        queue = self.scan_queue = deque()
        self.scan_complete = False
        self.scan_widgets = []
        self.next_scan = None
        boundaries, worktrees, owners = [], [], {}
        cache = None

        def emit(path, value):
            if not token.is_set():
                queue.append((path, value, owners.get(path)))

        def task(_):
            nonlocal cache
            cache = ScanCache(previous)
            t0 = time.perf_counter()

            early = {}

            def first_row(path):
                if not early and path not in ignored and not token.is_set():
                    try:
                        early[path] = inspect(path, scan_cache=cache)
                    except (Stop, OSError) as exc:
                        early[path] = exc
                    emit(path, early[path])

            def scan_tree(target):
                if token.is_set():
                    return [], [], []
                wt = []
                found_paths, found_errors = scan(
                    target, worktrees=wt, cancelled=token.is_set, stamps=cache.stamps,
                    on_repo=first_row if target == root and not previous else None)
                return found_paths, wt, found_errors

            extras = sorted(extra_paths)
            valid_extras = []
            for ext in extras:
                if token.is_set():
                    return
                if not ext.is_dir() or linked(ext) or inside_worktree(ext):
                    emit(None, f"外部目录不可用，已跳过 · {ext}")
                else:
                    valid_extras.append(ext)

            with ThreadPoolExecutor(max_workers=min(LOCAL_WORKERS, 1 + len(valid_extras))) as pool:
                root_future = pool.submit(scan_tree, root)
                ext_futures = [(ext, pool.submit(scan_tree, ext)) for ext in valid_extras]
                paths, wt_root, errors = root_future.result()
                worktrees.extend(wt_root)
                for err in errors:
                    emit(None, err)
                seen = set(paths)
                ext_folders = []
                for ext, future in ext_futures:
                    ext_paths, wt_ext, ext_errors = future.result()
                    worktrees.extend(wt_ext)
                    for err in ext_errors:
                        emit(None, err)
                    if ext_paths:
                        for p in ext_paths:
                            owners[p] = ext
                            if p not in seen:
                                seen.add(p)
                                paths.append(p)
                    elif not ext_errors:
                        owners[ext] = ext
                        ext_folders.append(LocalFolder(ext, False))

            if token.is_set():
                return
            boundaries.extend(paths)
            t_scan = time.perf_counter()
            folders, discovered = [], {}

            def inspect_and_folders(path):
                repo = early.get(path)
                if isinstance(repo, Exception):
                    return repo
                if repo is None:
                    repo = inspect(path, scan_cache=cache)
                    emit(path, repo)
                if token.is_set():
                    return repo, [], ""
                found_folders, warn_msg = [], ""
                try:
                    found_folders = local_folders(repo, code_tracked_dirs(repo))
                except (OSError, Stop) as exc:
                    warn_msg = f"无法列出非仓库目录 · {path} · {exc}"
                return repo, found_folders, warn_msg

            def found(path, value):
                if isinstance(value, Exception):
                    if path not in early:
                        emit(path, value)
                    return
                repo, found_folders, warn_msg = value
                discovered[path] = repo
                folders.extend(found_folders)
                if warn_msg:
                    emit(None, warn_msg)

            batch([p for p in paths if p not in ignored], inspect_and_folders, found,
                  workers=min(4, LOCAL_WORKERS), cancelled=token.is_set, independent=True)
            if token.is_set():
                return
            t_inspect = time.perf_counter()
            mapped = set()
            try:
                book = catalog.load(target_catalog)
                if custom_catalog and book is None:
                    reports.append((None, f"自定义清单不存在 · {target_catalog}", {}))
                if token.is_set():
                    return
                if root not in ignored and (book is not None or not custom_catalog):
                    try:
                        book, messages = catalog.discover(root, book, discovered, file=target_catalog)
                        for message in messages:
                            emit(None, message)
                    except (OSError, Stop) as exc:
                        emit(None, f"自动登记失败 · {exc}")
                        book = catalog.load(target_catalog)
                if book:
                    overrides = {}
                    for entry in book.entries:
                        if token.is_set():
                            return
                        if entry.location != "external":
                            continue
                        for p, repo in discovered.items():
                            if not p.is_relative_to(root) and manifest.same_remote(repo.url, entry.url):
                                overrides[entry] = p
                                break
                        else:
                            rel_target = entry.target(root)
                            if (rel_target is not None and rel_target not in ignored
                                    and rel_target.is_dir() and not linked(rel_target)
                                    and (rel_target / ".git").is_dir() and not linked(rel_target / ".git")):
                                try:
                                    rel_repo = inspect(rel_target)
                                    if manifest.same_remote(rel_repo.url, entry.url):
                                        owners[rel_target] = rel_target
                                        discovered[rel_target] = rel_repo
                                        boundaries.append(rel_target)
                                        overrides[entry] = rel_target
                                        emit(rel_target, rel_repo)
                                except (Stop, OSError):
                                    pass
                    known_urls = {p: r.url for p, r in discovered.items() if r.remote == "origin"}
                    statuses = {}
                    # 本轮已检查过的本地普通仓，可直接核对 origin；异常与外部位置走完整分类。
                    pending = []
                    for entry in book.entries:
                        path = entry.target(root, overrides)
                        if path in ignored:
                            continue
                        if (entry.location in ("root", "child") and path in known_urls
                                and manifest.same_remote(known_urls[path], entry.url)):
                            statuses[entry] = catalog.MATCH
                        else:
                            pending.append(entry)
                    for i in range(0, len(pending), LOCAL_WORKERS * 4):
                        if token.is_set():
                            return
                        part = catalog.Book(book.file, book.raw, tuple(pending[i:i + LOCAL_WORKERS * 4]))
                        statuses.update(catalog.assess(root, part, ignored, overrides=overrides,
                                                       known_urls=known_urls))
                    statuses = {e: statuses[e] for e in book.entries if e in statuses}
                    mapped = {e.target(root, overrides) for e in statuses
                              if e.target(root, overrides) is not None}
                    reports.append((book, statuses, overrides))
            except (OSError, Stop) as exc:
                reports.append((None, str(exc), {}))
            t_catalog = time.perf_counter()
            emit(None, f"扫描耗时 · 目录 {int((t_scan - t0) * 1000)} ms · "
                       f"inspect {int((t_inspect - t_scan) * 1000)} ms · "
                       f"清单核对 {int((t_catalog - t_inspect) * 1000)} ms · "
                       f"总计 {int((t_catalog - t0) * 1000)} ms")
            for folder in folders:
                if folder.path not in mapped and folder.path not in ignored:
                    emit(folder.path, folder)
            for folder in ext_folders:
                emit(folder.path, folder)
        def done():
            self.boundaries = boundaries
            self.worktrees = worktrees
            self.extra_owners = owners
            if reports:
                yield from self.display_catalog(*reports[0])
            for path in unchecked:
                if path in self.repos:
                    self.table.item(self.rows[path], 0).setCheckState(Qt.Unchecked)
            self.scan_entries = cache.snapshot()
            self.scan_scope = scope
            self.scan_ready = True
            self._workspace_epoch += 1
            self._folder_accepted_text = str(self.root)

        self.scan_tail = done()
        self.start("扫描", task)
        QTimer.singleShot(0, lambda: self.drain_scan(token))


    def display_catalog(self, book, statuses, overrides=None):
        self.book = book
        self.catalog_overrides = dict(overrides or {})
        self.catalog_bar.show()
        self._schedule_catalog_layout()
        self.restore_button.setVisible(False)
        active_file = self.catalog_file()
        display_file = active_file.name if active_file else catalog.FILENAME
        if self.has_custom_catalog():
            display_file += "（自定义）"
        if book is None:
            reason = "文件不存在" if (isinstance(statuses, str) and "不存在" in statuses) else "格式异常"
            self.catalog_label.setText(f"{display_file}  ·  {reason}，请查看操作记录")
            self.catalog_label.setToolTip(str(active_file) if active_file else "")
            self.log(f"未加载 {active_file} · {statuses}")
            self._schedule_catalog_rows()
            return
        self.match_action.setVisible(False)
        matched, conflicts = 0, 0
        for entry, state in statuses.items():
            yield True
            path = entry.target(self.root, overrides)
            if path is not None and any(path == wt or wt in path.parents for wt in self.worktrees):
                continue
            if path is not None and path in self.rows:
                row = self.rows[path]
                if path not in self.repos:
                    conflicts += 1
                    continue
                if state == catalog.MATCH and manifest.same_remote(self.repos[path].url, entry.url):
                    matched += 1
                    self.table.item(row, 4).setText("已关联 · 就绪")
                    self.table.item(row, 4).setToolTip(entry.slug)
                    continue
                state = "需要核对 · 仓库地址不匹配"
                self.repos.pop(path)
                self.row_states[path] = Stop("仓库地址不匹配")
                self.table.item(row, 0).setCheckState(Qt.Unchecked)
                self.table.item(row, 0).setFlags(Qt.ItemIsEnabled)
                cred = self.table.cellWidget(row, 3)
                if cred is not None:
                    self.scan_widgets.remove(cred)
                    cred.setEnabled(False)
            else:
                row = self.table.rowCount()
                self.table.insertRow(row)
                row_key = path if path is not None else entry
                self.catalog_rows[row_key] = row
                if path is not None:
                    self.install_ignore(row, path)
                label_name = (self.name(path) if path is not None
                              else f"外部 / {entry.name}（未指定位置）")
                tip_path = (f"{entry.relative} → {path}" if entry.location == "external" and entry.relative and path is not None
                            else str(path) if path is not None else "点击克隆时可手动选择本地目录")
                for col, text in enumerate([label_name, "—", entry.slug.split("/", 1)[1],
                                            entry.slug.split("/", 1)[0], state]):
                    item = QTableWidgetItem(text)
                    item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    if col == 0:
                        item.setToolTip(str(path) if path is not None else tip_path)
                    else:
                        item.setToolTip(entry.url)
                    self.table.setItem(row, col, item)
                if state == catalog.MISSING:
                    self.missing[row_key] = entry
                    self.install_account(row, path if path is not None else self.root, entry.url)
                    self.table.setCellWidget(row, 1, button("克隆", lambda _=False, e=entry:
                        self.choose_restore(book, [e], single=True)))
                    state += f" · {entry.slug.split('/', 1)[0]}"
                elif state == catalog.MATCH:
                    matched += 1
                    self.table.setCellWidget(row, 1, button("打开", lambda _=False, p=path:
                        self.open_folder(p)))
                self.lock_scan_row(row)
            cell = self.table.item(row, 4)
            cell.setText(state)
            cell.setToolTip(f"{state} · {entry.url}")
            if state.startswith("需要核对"):
                conflicts += 1
                cell.setForeground(Qt.darkRed)
                label_err = self.name(path) if path is not None else f"外部 / {entry.name}"
                self.log(f"【{label_err}】{state} · 清单目标 {entry.url}")
        self.catalog_label.setText(f"{display_file}   ·   已关联 {matched}   ·   本地缺失 {len(self.missing)}   ·   需核对 {conflicts}")
        self.catalog_label.setToolTip(str(book.file))
        self.restore_button.setVisible(bool(self.missing))
        self.restore_button.setText(f"恢复缺失仓库 ({len(self.missing)})")
        self.restore_action.setEnabled(bool(self.missing))
        self.count()
        self._schedule_catalog_rows()

    @_manual_guard("切换工作目录")
    def open_folder(self, path):
        if self._reject_if_range_busy("切换工作目录"):
            return
        self.folder.setText(str(path))
        self.rescan()

    def restore_missing(self):
        self.choose_restore(self.book, list(self.missing.values()))

    @_manual_guard("恢复仓库")
    def choose_restore(self, book, entries, *, single=False):
        if self._reject_if_range_busy("恢复仓库"):
            return
        entries = [e for e in entries if e.target(self.root) is None or e.target(self.root) not in self.ignored]
        if not entries:
            return self.warn("没有可恢复的仓库，请核对目录和清单")
        picked = project_ui.catalog_choices(self, entries, single=single, return_targets=True)
        if not picked:
            return
        selected, target_overrides = picked
        keys = {e: self.accounts.identity(target_overrides[e], e.url, choice)
                for e, choice in selected.items()}
        def restored():
            if not self._begin_manual_guard("恢复仓库后更新范围"):
                return
            try:
                extras_changed = False
                for e, choice in selected.items():
                    path = target_overrides[e]
                    if isinstance(self.events.get(path), str):
                        self.accounts.bind(path, e.url, choice)
                        if e.location == "external" and not path.is_relative_to(self.root) and path not in self.extras:
                            self.extras.add(path)
                            extras_changed = True
                if extras_changed:
                    self.settings.setValue(self.extra_key(), json.dumps(sorted(map(str, self.extras))))
                    self.settings.sync()
                self.rescan()
            finally:
                self._end_manual_guard()
        self.start("恢复", lambda emit: catalog.restore(self.root, book, keys, emit, target_overrides=target_overrides),
                   len(keys), restored)
    @_manual_guard("执行同步或预览")
    def operate(self, title, fn, paths=None, identities=None, preview_events=None,
                result_mode=None, batch_target=None, repo_states=None, preview_errors=None):
        paths = self.selected() if paths is None else paths
        if result_mode is None:
            result_mode = PREVIEW_MODES.get(title)
        if not paths:
            if result_mode in MODE_OPERATIONS and batch_target is None:
                self._publish_batch_result(BatchResult(
                    operation=MODE_OPERATIONS[result_mode], mode=result_mode, status="empty",
                    message="未选择可操作的仓库，未执行", root=self.root))
            self.warn("请扫描目录并勾选可操作的仓库")
            return
        children = [*self.boundaries, *self.worktrees]
        repos = self.repos.copy()
        if repo_states:
            repos.update(repo_states)
        errors = dict(preview_errors or {})
        for failed_path in errors:
            repos.pop(failed_path, None)
        if identities is None:
            identities = {p: self.accounts.identity(p, repos[p].url)
                          for p in paths if p not in errors}
        is_preview = title in PREVIEW_MODES
        local_only = title in ("快照预览", "保存快照")
        preview_events = dict(preview_events or {})
        unchanged = {"已是最新", "空仓库，无需同步"}

        def refresh_repo(path):
            try:
                updated = inspect(path)
                previous = repos[path]
                if updated.branch == previous.branch and updated.url == previous.url:
                    repos[path] = updated
            except Exception:
                pass

        def action(path):
            if path in errors:
                raise errors[path]
            identities[path].check()
            try:
                result = fn(repos[path], children, identities[path])
                if is_preview and not local_only:
                    report = large_files.check_committed_large_files(result.repo, result.upstream)
                    if report.has_issues:
                        return LargeFilePause(
                            f"已暂停 · 待推送提交中有 {len(report.items)} 项超过 10 MiB",
                            large_file_details(report), report.advice)
            except Exception as exc:
                if not is_preview and not isinstance(exc, MergeConflict):
                    refresh_repo(path)
                raise
            if not is_preview and not (isinstance(result, str) and (result in unchanged or result.startswith("无需"))):
                refresh_repo(path)
            return result

        def task(emit):
            t0 = time.perf_counter()
            batch(paths, action, emit, reverse=title in ("推送", "同步", "保存快照"),
                  workers=LOCAL_WORKERS if local_only else NET_WORKERS)
            emit(None, f"{title}耗时 · {int((time.perf_counter() - t0) * 1000)} ms")
        def done():
            self.repos.update(repos)
            if is_preview:
                self.approve(identities, mode=PREVIEW_MODES[title], batch_target=batch_target)
            elif title in ("拉取", "同步"):
                if title == "同步":
                    _, preview_failed, execution_failed = self.batch_counts()
                    paused, pause_note = self.large_file_pauses()
                    incomplete = preview_failed + execution_failed + paused
                    if incomplete:
                        self.log(f"本次同步共 {incomplete} 个仓库未完成"
                                 f"（预览失败 {preview_failed} 个，执行失败 {execution_failed} 个）{pause_note}")
                self.report_conflicts()
        self.start(title, task, len(paths), done, preview_events=preview_events,
                   result_mode=result_mode, batch_target=batch_target)



    def report_conflicts(self):
        conflicts = []
        lines = []
        for path, error in sorted(self.events.items()):
            if not isinstance(error, MergeConflict):
                continue
            conflicts.append((path, self.name(path)))
            lines.append(f"【{self.name(path)}】\n{error}")
            self.repos.pop(path, None)
            self.row_states[path] = error
            row = self.rows[path]
            item = self.table.item(row, 0)
            item.setCheckState(Qt.Unchecked)
            item.setFlags(Qt.ItemIsEnabled)
            cred = self.table.cellWidget(row, 3)
            if cred is not None:
                cred.setEnabled(False)
        if not lines:
            return
        self.count()
        dlg = QDialog(self)
        dlg.setAttribute(Qt.WA_DeleteOnClose)
        dlg.setWindowTitle("RepoRelay · 合并冲突")
        dlg.resize(740, 480)
        layout = QVBoxLayout(dlg)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(12)
        layout.addWidget(label(f"{len(lines)} 个仓库因合并冲突暂停", "title"))
        view = QTextEdit()
        view.setReadOnly(True)
        view.setPlainText("\n\n".join(lines))
        layout.addWidget(view, 1)

        def make_vscode_handler(repo_path, repo_name):
            def on_open():
                try:
                    open_in_vscode(repo_path)
                    self.log(f"【{repo_name}】已在 VS Code 中打开目录 · {repo_path}")
                except Stop as exc:
                    self.log(f"【{repo_name}】打开 VS Code 失败 · {exc}")
                    QMessageBox.warning(dlg, "打开 VS Code 失败", str(exc))
            return on_open

        def make_abort_handler(repo_path, repo_name, status_lbl, abort_btn):
            def on_abort():
                ans = QMessageBox.question(
                    dlg,
                    "确认放弃合并",
                    f"确定放弃【{repo_name}】本次合并吗？\n\n"
                    "将回到合并前本地提交（保留拉取前快照、未跟踪文件与已忽略文件），"
                    "并在执行前把冲突及已修改文件备份到 .git/reporelay-merge-backup-… 目录，"
                    "同时保留非冲突文件的未提交改动。",
                    QMessageBox.Yes | QMessageBox.Cancel,
                    QMessageBox.Cancel,
                )
                if ans != QMessageBox.Yes:
                    return
                abort_btn.setEnabled(False)
                try:
                    res = safe_abort_merge(repo_path)
                except (Stop, OSError) as exc:
                    abort_btn.setEnabled(True)
                    self.log(f"【{repo_name}】放弃合并失败 · {exc}")
                    QMessageBox.warning(dlg, "放弃合并失败", str(exc))
                    return
                notes = [f"已放弃合并，回到本地提交 {res.head[:8]}"]
                if res.restored:
                    notes.append(f"已保留非冲突未提交改动 {len(res.restored)} 项")
                if res.backup_dir is not None:
                    notes.append(f"备份位置：{res.backup_dir}")
                msg = " · ".join(notes)
                status_lbl.setText(f"{repo_name} · 已放弃合并")
                self.log(f"【{repo_name}】{msg}")
                self.rescan_single(repo_path)
            return on_abort

        for path, repo_name in conflicts:
            row_layout = QHBoxLayout()
            status_lbl = label(repo_name)
            status_lbl.setToolTip(str(path))
            open_btn = button("在 VS Code 中打开", make_vscode_handler(path, repo_name))
            abort_btn = QPushButton("放弃合并（保留改动）")
            abort_btn.clicked.connect(make_abort_handler(path, repo_name, status_lbl, abort_btn))
            row_layout.addWidget(status_lbl, 1)
            row_layout.addWidget(open_btn)
            row_layout.addWidget(abort_btn)
            layout.addLayout(row_layout)

        info = label("点击「在 VS Code 中打开」解决冲突并执行 git merge --continue；"
                     "或点击「放弃合并（保留改动）」安全回退到合并前快照。处理后请重新扫描。")
        info.setWordWrap(True)
        layout.addWidget(info)
        line(layout, None, button("知道了", dlg.accept, True))
        dlg.open()

    def open_sync_menu(self):
        self.sync_menu.exec(self.sync_button.mapToGlobal(self.sync_button.rect().bottomLeft()))

    def operate_mode(self, mode, paths=None, batch_target=None, repo_states=None, preview_errors=None):
        if mode not in MODE_PREVIEW_TITLES:
            raise Stop(f"不支持的操作模式 · {mode}")
        self.operate(MODE_PREVIEW_TITLES[mode], PREVIEW_ACTIONS[mode], paths=paths,
                     result_mode=mode, batch_target=batch_target,
                     repo_states=repo_states, preview_errors=preview_errors)

    def _retry_state_error(self, path):
        if path in self.ignored:
            return Stop("仓库已被忽略，无法重试；请先在「已忽略」中恢复显示并重新扫描")
        if not path.exists():
            return Stop("仓库目录不存在，可能已被移动或删除")
        if not path.is_dir():
            return Stop("仓库路径不是目录，无法重试")
        if path not in self.rows:
            return Stop("仓库已不在当前列表，无法重试；请重新扫描工作区后再操作")
        return None

    def _retry_busy(self):
        if self._reject_if_scheduled_busy("重试失败仓库"):
            return True
        if self.worker or self.download_worker or self.confirming:
            self.warn("任务仍在执行或等待确认，请完成后再重试")
            return True
        return False

    def _retry_root_ready(self, batch):
        if not self.root:
            self.warn("请先选择并重新扫描工作目录")
            return False
        if batch.root is not None and batch.root != self.root:
            self.warn("工作目录已切换，请重新扫描后再重试")
            return False
        return True

    def _retry_items(self, items, mode, batch):
        paths = []
        repo_states = {}
        preview_errors = {}
        for item in items:
            path = item.path
            if path in paths:
                continue
            paths.append(path)
            problem = self._retry_state_error(path)
            if problem is not None:
                preview_errors[path] = problem
                continue
            try:
                repo_states[path] = inspect(path)
            except (MergeConflict, MergePending) as exc:
                preview_errors[path] = exc
            except Exception as exc:
                preview_errors[path] = Stop(f"无法读取仓库状态 · {exc}")
        self.operate_mode(mode, paths=paths, batch_target=batch,
                          repo_states=repo_states, preview_errors=preview_errors)

    def retry_failed_batches(self):
        if self._retry_busy():
            return
        batch = self.batch_result
        if batch is None:
            return self.warn("当前没有可重试的批量结果")
        if not self._retry_root_ready(batch):
            return
        if batch.mode not in MODE_PREVIEW_TITLES:
            return self.warn("该结果缺少可重试的操作模式，请重新发起预览")
        items = []
        seen = set()
        for item in batch.items:
            if item.category == RESULT_FAILED and item.path not in seen:
                seen.add(item.path)
                items.append(item)
        if not items:
            conflict_count = batch.counts.get(RESULT_CONFLICT, 0)
            if conflict_count:
                return self.warn(
                    f"当前没有失败仓库可重试；{conflict_count} 个冲突仓库需先人工解决，再重新预览和确认")
            return self.warn("当前没有失败仓库可重试")
        self._retry_items(items, batch.mode, batch)

    def retry_failed_item(self, path):
        if self._retry_busy():
            return
        batch = self.batch_result
        if batch is None:
            return self.warn("当前没有可重试的批量结果")
        if not self._retry_root_ready(batch):
            return
        item = batch.get_item(Path(path))
        if item is None:
            return self.warn("未找到对应的结果项，请刷新后重试")
        if item.category == RESULT_CONFLICT:
            return self.warn(
                "该仓库存在未解决的合并冲突，请先人工解决后再重新预览，不会自动重试未解决的冲突")
        if item.category != RESULT_FAILED:
            return self.warn("仅失败仓库可以重试；成功、无需同步、跳过和冲突仓库不可自动重试")
        mode = batch.mode if batch.mode in MODE_PREVIEW_TITLES else item.mode
        if mode not in MODE_PREVIEW_TITLES:
            return self.warn("该结果缺少可重试的操作模式，请重新发起预览")
        self._retry_items([item], mode, batch)

    def snapshot_only(self):
        self.operate_mode("snapshot")

    def snapshot_single(self, path):
        if self.worker or self.download_worker:
            return self.warn("任务仍在执行，请等待结束后再操作")
        if not self.root or path not in self.repos:
            return self.warn("该仓库当前未就绪，请先处理状态或重新扫描")
        self.operate_mode("snapshot", paths=[path])

    def download(self):
        self.operate("拉取", pull)

    def prepare(self):
        self.operate_mode("push")

    def synchronize(self):
        self.operate_mode("sync")

    def synchronize_with_snapshot(self):
        self.operate_mode("sync_snapshot")

    def sync_with_snapshot_single(self, path):
        if self.worker or self.download_worker:
            return self.warn("任务仍在执行，请等待结束后再操作")
        if not self.root or path not in self.repos:
            return self.warn("该仓库当前未就绪，请先处理状态或重新扫描")
        self.operate_mode("sync_snapshot", paths=[path])

    def rule_targets(self):
        if not self.root:
            return []
        sibling = self.root.parent / catalog.SIBLING
        return [
            p for p in self.selected()
            if p != self.root
            and p.is_relative_to(self.root)
            and p != sibling
            and p not in self.ignored
            and p not in self.extra_owners
            and p not in self.worktrees
            and not linked(p)
            and not inside_worktree(p)
        ]

    def all_rule_repos(self):
        if not self.root:
            return []
        sibling = self.root.parent / catalog.SIBLING
        return [
            p for p in self.repos
            if p != self.root
            and p.is_relative_to(self.root)
            and p != sibling
            and p not in self.ignored
            and p not in self.extra_owners
            and p not in self.worktrees
            and not linked(p)
            and not inside_worktree(p)
        ]

    @_manual_guard("编辑规则")
    def edit_rules(self, *, return_to_mode=None, initial_path=None):
        if self.worker:
            return
        if not self.root:
            return self.warn("请先选择并扫描工作目录")
        repo_list = list(self.all_rule_repos())
        initial_target = None
        if initial_path is not None and self._eligible_for_rules(initial_path):
            if initial_path not in repo_list:
                repo_list.append(initial_path)
            initial_target = (initial_path, rules.SOURCE_NAME, False)
        action, saved_any = rules_ui.editor_dialog(
            self, self.root, repo_list, initial_target=initial_target
        )
        if saved_any:
            self.log("规则文件已保存（未修改 Git 索引）")
        if action == "sync" or return_to_mode is not None:
            mode = return_to_mode or "daily"
            if not self.rule_targets():
                self.warn(
                    "请先在主窗口勾选工作目录内的独立子仓库后再预览同步"
                    "（根仓库、同级知识库与外部目录项目不参与规则同步）"
                )
                return
            self.sync_rules(mode=mode)
    @_manual_guard("同步规则")
    def sync_rules(self, *, mode="daily"):
        if self.worker:
            return
        if not self.root:
            return self.warn("请先选择并扫描工作目录")
        targets = self.rule_targets()
        if not targets:
            return self.warn(
                "请先勾选工作目录内的独立子仓库"
                "（根仓库、同级知识库与外部目录项目不参与规则同步）"
            )
        root = self.root
        catalog_file = self.catalog_file()
        catalog_overrides = dict(self.catalog_overrides)

        def prepare_plan():
            try:
                return rules.preview(
                    root,
                    targets,
                    mode=mode,
                    catalog_file=catalog_file,
                    catalog_overrides=catalog_overrides,
                ), None
            except (rules.RuleError, Stop, OSError) as exc:
                return None, exc

        def on_preview(outcome):
            plan, exc = outcome
            if exc is not None:
                self.log(f"规则同步预览失败 · {exc}")
                rules_ui.show_source_error(self, str(exc))
                return
            if not self._begin_manual_guard("规则同步预览"):
                return
            try:
                action = rules_ui.preview_dialog(self, plan)
            finally:
                self._end_manual_guard()
            if action is None:
                self.log("已取消同步规则，未修改子仓库文件")
                return
            kind, payload = action
            if kind == "switch_mode":
                self.sync_rules(mode=payload)
                return
            if kind == "edit_source":
                self.edit_rules(return_to_mode=payload)
                return
            selected_paths = payload
            if not selected_paths:
                self.log("未勾选任何可写入的子仓库，未执行规则同步")
                return

            def on_applied(report):
                summary = (
                    f"规则同步{'已中止' if report.aborted else '完成'} · "
                    f"已写入 {report.count('written')} · "
                    f"无需变更 {report.count('unchanged')} · "
                    f"已跳过 {report.count('skipped')} · "
                    f"失败 {report.count('failed')}"
                )
                if report.aborted:
                    summary += f" · {report.abort_reason}"
                self.log(summary)
                for item in report.results:
                    if item.status in ("written", "skipped", "failed"):
                        self.log(f"【{item.rel_name}】{item.file_name} · {item.status} · {item.detail}")
                if rules_ui.result_dialog(self, report):
                    self.sync_rules(mode=mode)

            self.single("同步规则", lambda: rules.apply(plan, selected_paths), on_applied, guard=True)

        self.single("规则同步预览", prepare_plan, on_preview, guard=True)
    @_manual_guard("确认并执行同步")
    def approve(self, identities, *, mode="push", batch_target=None):
        def preview_order(item):
            path, plan = item
            if isinstance(plan, (Exception, LargeFilePause)):
                tier = 1
            elif plan.changes or plan.ahead or plan.behind:
                tier = 0
            elif plan.dirty or plan.skipped:
                tier = 2
            else:
                tier = 3
            return tier, path

        def ask(*args, **kwargs):
            self._set_confirming(True)
            try:
                return confirm(*args, **kwargs)
            finally:
                self._set_confirming(False)

        ordered = sorted(self.events.items(), key=preview_order)
        plans = {}
        lines = []
        if mode == "snapshot":
            for path, plan in ordered:
                if isinstance(plan, Exception):
                    lines.append(f"【{self.name(path)}】跳过 · {plan}\n")
                    continue
                r = plan.repo
                lines.append(f"【{self.name(path)}】{r.branch}   待保存 {len(plan.changes)} 项 · 排除 {len(plan.skipped)} 项")
                lines.extend(f"  {op}   {name!r}" for name, op in plan.changes)
                lines.extend(f"  跳过   {name!r} · {why}" for name, why in plan.skipped)
                lines.append("")
                if plan.changes:
                    plans[path] = plan
            if not plans:
                self.log("没有可保存的本地改动。\n" + "\n".join(lines))
                preview_failed = sum(isinstance(v, Exception) for v in self.events.values())
                if preview_failed:
                    self.log(f"本批共 {len(self.events)} 个仓库，未完成 {preview_failed} 个"
                             f"（预览失败 {preview_failed} 个，执行失败 0 个）")
                self._finish_preview_only_result(
                    "snapshot", batch_target, status="completed", message="没有可保存的本地改动")
                return
            hint = ("请核对新增、修改与删除。常见产物目录、Git 忽略项和受保护文件不会提交，预览中列为跳过项。"
                    "确认后仅提交到本地当前分支，不拉取也不推送。取消不会生成提交。")
            message = ask(self, f"确认保存快照 {len(plans)} 个仓库", hint,
                          "\n".join(lines), "确认保存快照", True,
                          default_message=datetime.now().strftime("本地快照 %Y-%m-%d %H:%M"))
            if message:
                self.operate("保存快照", lambda r, c, k: save_snapshot(plans[r.path], c, k, message),
                             list(plans), identities, preview_events=dict(self.events),
                             result_mode="snapshot", batch_target=batch_target)
            else:
                self.log("已取消保存快照，未生成本地提交")
                self._finish_preview_only_result(
                    "snapshot", batch_target, status="cancelled",
                    message="已取消保存快照，未生成本地提交", planned_paths=set(plans))
            return
        sync = mode in ("sync", "sync_snapshot")
        take_snapshot = mode != "sync"
        for path, plan in ordered:
            if isinstance(plan, (Exception, LargeFilePause)):
                lines.append(f"【{self.name(path)}】跳过 · {plan}\n")
                continue
            r = plan.repo
            direction = "↔" if sync else "→"
            incoming = f" · 待拉取 {plan.behind} 个提交" if sync else ""
            dirty_note = " · 未保存本地改动（不提交）" if not take_snapshot and plan.dirty else ""
            lines.append(f"【{self.name(path)}】凭证 {identities[path].label} · {r.branch} {direction} {r.remote}/{r.target}   已有 {plan.ahead} 个待推提交{incoming}{dirty_note}")
            if re.match(r"^(?:https?|ssh)://", r.url) or re.match(r"^[^/]+@[^:]+:", r.url):
                safe_url = re.sub(r"(://)[^/]*@", r"\1", r.url).split("?")[0].split("#")[0]
                lines.append("  " + safe_url)
            if take_snapshot:
                lines.extend(f"  {op}   {name!r}" for name, op in plan.changes)
                lines.extend(f"  跳过   {name!r} · {why}" for name, why in plan.skipped)
            lines.append("")
            if plan.changes or plan.ahead or plan.behind:
                plans[path] = plan
        operation = "同步" if sync else "推送"
        if not plans:
            if mode == "sync" and any(not isinstance(p, (Exception, LargeFilePause)) and p.dirty for p in self.events.values()):
                self.log("没有可同步的已提交内容（工作区有未保存改动，未自动提交）。\n" + "\n".join(lines))
                message = "没有可同步的已提交内容（工作区有未保存改动，未自动提交）"
            else:
                self.log(f"没有可{operation}的内容。\n" + "\n".join(lines))
                message = f"没有可{operation}的内容"
            preview_failed = sum(isinstance(v, Exception) for v in self.events.values())
            paused, pause_note = self.large_file_pauses()
            incomplete = preview_failed + paused
            if incomplete:
                summary = (f"本次同步共 {incomplete} 个仓库未完成" if sync else
                           f"本批共 {len(self.events)} 个仓库，未完成 {incomplete} 个")
                self.log(f"{summary}（预览失败 {preview_failed} 个，执行失败 0 个）{pause_note}")
            self._finish_preview_only_result(
                mode, batch_target, status="completed", message=message)
            return
        if mode == "sync":
            hint = "确认后按需合并远端并推送已有提交，不自动提交未保存的本地改动。冲突仓库暂停，其他仓库继续。"
        elif mode == "sync_snapshot":
            hint = "确认后逐仓提交本地改动、合并远端并按需推送。冲突仓库暂停，其他仓库继续。已有提交会随历史推送。"
        else:
            hint = "请核对新增、修改与删除。常见产物目录和 Git 忽略项不会提交，预览中列为跳过项。取消不会提交或推送。"
        hint += "待推送历史中有文件超过 10 MiB 时暂停该仓，其他仓库继续。不会自动改写历史。"
        message = ask(self, f"确认{operation} {len(plans)} 个仓库", hint,
            "\n".join(lines), "确认同步" if sync else "确认提交并推送", any(p.changes for p in plans.values()))
        if message:
            self.operate(operation, lambda r, c, k: publish(plans[r.path], c, k, message, sync=sync, take_snapshot=take_snapshot),
                         list(plans), identities, preview_events=dict(self.events),
                         result_mode=mode, batch_target=batch_target)
        else:
            cancel_message = "已取消同步，未提交、合并或推送" if sync else "已取消提交和推送"
            self.log(cancel_message)
            self._finish_preview_only_result(
                mode, batch_target, status="cancelled",
                message=cancel_message, planned_paths=set(plans))



    def single(self, title, fn, done, *, guard=False):
        if guard and not self._begin_manual_guard(title):
            return
        try:
            values = []
            def task(emit):
                values.append(fn())
            self.start(title, task, 1, lambda: done(values[0]))
        finally:
            if guard:
                self._end_manual_guard()

    def match_code(self):
        logins = list(self.accounts.logins) or [""]
        def query():
            choices, errors = {}, []
            for login in logins:
                try:
                    choices.update(github_projects.list_projects(login))
                except (Stop, ValueError, OSError) as exc:
                    errors.append(f"\n{login} {exc}")
            return choices, "".join(errors)
        def choose(result):
            choices, error = result
            selection = project_ui.mapping(self, choices, error)
            if selection is None:
                return
            try:
                entries = github_projects.matched(choices, selection)
                self.write_manifest(json.dumps(entries, indent=2, ensure_ascii=False))
            except (Stop, OSError) as exc:
                self.warn(exc)
        self.single("查询 GitHub 子仓库", query, choose)

    @_manual_guard("新增外部目录")
    def add_external_project(self):
        if not self.root:
            return self.warn("请先选择并扫描工作目录")
        if self._reject_if_range_busy("新增外部目录"):
            return
        raw = QFileDialog.getExistingDirectory(self, "选择要加入列表的其他目录项目",
            str(self.root.parent), QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks)
        if not raw:
            return
        self.add_external_path(Path(raw))

    @_manual_guard("新增外部目录")
    def add_external_path(self, raw_path):
        if not self.root:
            return self.warn("请先选择并扫描工作目录")
        if self._reject_if_range_busy("新增外部目录"):
            return
        path = Path(raw_path)
        if not path.is_dir() or linked(path):
            return self.warn("请选择存在的普通文件夹（不支持符号链接）")
        chosen = path.resolve()
        if chosen == self.root:
            return self.warn("该目录已经是当前工作目录")
        if chosen.is_relative_to(self.root):
            if chosen in self.ignored:
                return self.warn("该目录已在当前工作目录中被忽略，请在「已忽略」中恢复显示")
            if chosen in self.rows:
                return self.warn("该项目已在当前列表中")
            self.setup_project(chosen)
            return
        if self.root.is_relative_to(chosen):
            return self.warn("不能将当前工作目录的上级目录作为外部项目添加")
        if inside_worktree(chosen):
            return self.warn("不支持添加关联工作树内的目录")
        if any(chosen == ext or chosen.is_relative_to(ext) or ext.is_relative_to(chosen) for ext in self.extras):
            return self.warn("该目录已在列表中")
        self.extras.add(chosen)
        self.log(f"已新增其他目录项目 · {chosen}")
        self.save_extras()

    @_manual_guard("项目建仓")
    def make_project(self):
        if not self.root:
            return self.warn("请先选择并扫描工作目录")
        if self._reject_if_range_busy("项目建仓"):
            return
        raw = QFileDialog.getExistingDirectory(self, "选择要独立建仓的项目文件夹",
            str(self.root), QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks)
        if not raw:
            return
        self.setup_project(Path(raw))

    @_manual_guard("项目建仓")
    def setup_project(self, path, *, default_mode=0, allow_external=False):
        if self._reject_if_range_busy("项目建仓"):
            return
        if path in self.ignored:
            return self.warn("此项目已忽略，请先在「已忽略」中恢复显示")
        choice = (project_ui.setup(self, path, default_mode=default_mode)
                  if default_mode else project_ui.setup(self, path))
        if not choice:
            return
        if len(choice) == 3:
            destination, create, selection = choice
            visibility = "private"
        else:
            destination, create, selection, visibility = choice
        try:
            url = github_projects.private_url(destination) if create else destination
        except Stop as exc:
            return self.warn(exc)
        if not create and not selection:
            selection = self.accounts.selected(path, url)
        key = self.accounts.identity(path, url, selection)
        allow_root = path == self.root and default_mode > 0
        allow_external = allow_external or (not path.is_relative_to(self.root))
        self.single("检查项目快照",
                    lambda: projects.prepare(self.root, path, destination, create, key,
                                             visibility=visibility, allow_root=allow_root,
                                             allow_external=allow_external),
                    lambda project: self.send_project(project, key, selection), guard=True)
    @_manual_guard("发布项目")
    def send_project(self, project, key, selection):
        plan = project.plan
        repo = plan.repo
        parent = project.parent
        lines = [self.name(repo.path), "凭证 · " + key.label, f"{repo.branch} → {repo.url}  [{repo.target}]",
                 f"已有 {plan.ahead} 个提交将随历史推送，新增快照包含 {len(plan.changes)} 项。"]
        if project.create:
            lines.insert(2, "可见性 · " + ("公开仓库（所有人可见）" if project.visibility == "public" else "私有仓库"))
        root_repo = self.repos.get(self.root)
        record = (self.book is not None or (root_repo and manifest.same_remote(
            root_repo.url, "git@github.com:lidefender/code.git")))
        try:
            catalog.slug_for(repo.url)
        except Stop:
            record = False
        expected = self.book.raw if self.book else None
        catalog_target = self.catalog_file()
        if record:
            lines.append(f"发布核验后登记到 {catalog_target.name}，不自动提交或推送清单。")
        if parent and (parent.tracked or not parent.ignored):
            lines.append(f"推送成功后将单独询问是否移交父仓，涉及 {len(parent.tracked)} 个跟踪文件。")
        lines.extend(f"{op}  {n!r}" for n, op in plan.changes)
        lines.extend(f"跳过  {n!r} · {why}" for n, why in plan.skipped)
        if project.create:
            confirm_label = "创建公开仓库并推送" if project.visibility == "public" else "创建私有仓库并推送"
        else:
            confirm_label = "确认提交并推送"
        message = confirm(self, "预览项目快照",
            "请核对文件与目标。待推送历史中有文件超过 10 MiB 时会停止推送，已提交的密钥不会被过滤。",
            "\n".join(lines), confirm_label, bool(plan.changes))
        if not message:
            self.log("取消发布，保留本地仓库和排除规则")
            self.rescan()
            return
        def publish_project():
            published = projects.send(project, key, message)
            note = ""
            if record:
                try:
                    note = catalog.register(self.root, published, expected, file=catalog_target)
                except (OSError, Stop, ValueError) as exc:
                    note = f"子仓已发布，清单登记失败 · {exc}"
            return published, note
        def complete(result):
            published, note = result
            if note:
                self.log(note)
            self.finish_project(project, published, key, selection)
        self.single("发布项目快照", publish_project, complete, guard=True)
    @_manual_guard("完成项目发布")
    def finish_project(self, project, repo, key, selection):
        self.accounts.bind(repo.path, repo.url, selection)
        self.log(f"【{self.name(repo.path)}】子仓远端已核验 {repo.head[:10]} · {repo.url}")
        parent = project.parent
        if parent and (parent.tracked or not parent.ignored):
            changes = [f"父仓库  {parent.path}"]
            if not parent.ignored:
                changes.append("追加忽略规则  " + projects.ignore_rule(parent.rel) + "/")
            changes.extend(f"停止跟踪  {parent.rel}/{name}" for name in parent.tracked)
            if confirm(self, "将目录移交给子仓库",
                       "仅在父仓本地提交以下变更，保留磁盘文件，不推送父仓。其他设备拉取父仓的删除提交前，请先备份并核对子仓内容。",
                       "\n".join(changes), "确认父仓本地提交"):
                def done(message):
                    self.log(message)
                    self.rescan()
                self.single("移交父仓跟踪范围",
                            lambda: projects.handover(project, repo, key), done, guard=True)
                return
            self.log("已取消移交，父仓未修改。可用已有地址重新进入项目建仓。")
        self.rescan()
    def write_manifest(self, text):
        file = QFileDialog.getSaveFileName(self, "保存到工作目录外", "repos.json", "JSON (*.json)")[0]
        if file:
            destination = Path(file)
            active = self.catalog_file()
            if (destination.resolve().name.casefold() == catalog.FILENAME.casefold()
                    or (active is not None and destination.resolve() == active.resolve())):
                return self.warn("此文件保留给工作区地址清单，请将分支清单另存为 repos.json。")
            destination.write_text(text, encoding="utf-8")
            self.log("已导出仓库清单 · " + file)

    def save_manifest(self):
        if not self.selected():
            return self.warn("请先勾选 SSH 或 GitHub HTTPS 仓库")
        inside = [self.repos[p] for p in self.selected() if p.is_relative_to(self.root)]
        if not inside:
            return self.warn("请先勾选当前工作目录内的 SSH 或 GitHub HTTPS 仓库（外部目录项目不写入工作区清单）")
        if len(inside) < len(self.selected()):
            self.log("导出清单已跳过工作目录外的外部项目")
        try:
            text = manifest.export(self.root, inside)
            self.write_manifest(text)
        except (OSError, Stop) as e:
            self.warn(e)

    @_manual_guard("从清单恢复")
    def load_manifest(self):
        if not self.root:
            return self.warn("请先选择并扫描目标目录，可以是空目录")
        if self._reject_if_range_busy("从清单恢复"):
            return
        file = QFileDialog.getOpenFileName(self, "选择可信的仓库清单", "", "JSON (*.json)")[0]
        if not file:
            return
        try:
            raw = catalog.read_raw(Path(file))
            if raw is None:
                raise Stop("清单文件已经移动")
            data = json.loads(raw.decode("utf-8-sig"))
            if isinstance(data, dict):
                book = catalog.Book(Path(file), raw, catalog.parse(raw)[1])
                return self.choose_restore(book, book.entries)
            entries = manifest.validate(data)
        except (Stop, OSError, ValueError) as e:
            return self.warn(e)
        entries = [e for e in entries if self.root / e["path"] not in self.ignored]
        if not entries:
            return self.warn("清单中的项目已全部忽略，可在「已忽略」中恢复显示")
        choices = project_ui.restore_choices(self, entries)
        if choices is None:
            return
        keys = {e["path"]: self.accounts.identity(self.root / e["path"], e["url"], choices[e["path"]])
                for e in entries}
        def restored():
            if not self._begin_manual_guard("清单恢复后更新范围"):
                return
            try:
                for entry in entries:
                    rel = entry["path"]
                    path = self.root / rel
                    if isinstance(self.events.get(path), str):
                        self.accounts.bind(path, entry["url"], choices[rel])
                self.rescan()
            finally:
                self._end_manual_guard()
        self.start("恢复", lambda emit: manifest.restore(self.root, entries, keys, emit),
                   len(entries), restored)
    def check_updates(self, *, silent=False):
        if not silent and self.available_update is not None:
            self.prompt_update(self.available_update)
            return
        if self.update_worker or self.download_worker:
            return
        if not silent:
            self.check_update_action.setEnabled(False)
            self.check_update_action.setText("正在检查更新…")
        outcome = []

        def task(emit):
            outcome.append(updater.check_update(timeout=6 if silent else 15))

        worker = Worker(task)
        self.update_worker = worker

        def done():
            error = worker.error
            self.update_worker = None
            worker.deleteLater()
            if self.available_update is None:
                self.check_update_action.setText("检查更新…")
            self.check_update_action.setEnabled(True)
            if error:
                if not silent:
                    self.warn(error)
                return
            result = outcome[0]
            if result.available and result.release is not None:
                self.available_update = result.release
                self.update_button.setText(f"更新到 v{result.release.version}")
                self.update_button.setObjectName("primary")
                self.update_button.style().unpolish(self.update_button)
                self.update_button.style().polish(self.update_button)
                self.update_button.show()
                self.check_update_action.setText(f"更新到 v{result.release.version}…")
                self.log(f"发现新版本 v{result.release.version}（当前 v{result.current}），点击顶部按钮或菜单「帮助 → 更新」可更新")
                if not silent:
                    self.prompt_update(result.release)
            elif not silent:
                note = "（暂无已发布版本）" if result.no_release else ""
                QMessageBox.information(self, "RepoRelay", f"当前已是最新版本 v{result.current}{note}")

        worker.finished.connect(done)
        worker.start()

    @_manual_guard("检查更新")
    def prompt_update(self, release):
        if self.worker or self.download_worker:
            return self.warn("任务仍在执行，请等待结束后再更新")
        target_dir, reason = updater.self_update_target()
        dlg = QDialog(self)
        dlg.setWindowTitle(f"发现新版本 v{release.version}")
        dlg.resize(680, 420)
        layout = QVBoxLayout(dlg)
        layout.addWidget(label(f"发现新版本 v{release.version}", "title"))
        hint_text = f"当前版本 v{APP_VERSION} → 最新版本 v{release.version}。"
        if reason:
            hint_text += f" {reason}。"
        info = label(hint_text)
        info.setWordWrap(True)
        layout.addWidget(info)
        view = QTextEdit()
        view.setReadOnly(True)
        details = [release.notes or "包含功能改进与问题修复。", "", f"下载地址：{release.url}",
                   f"SHA-256：{release.sha256}"]
        view.setPlainText("\n".join(details))
        layout.addWidget(view)
        action = button("立即下载并更新" if target_dir else "打开发布页面", dlg.accept, True)
        cancel = button("稍后再说", dlg.reject)
        line(layout, None, cancel, action)
        cancel.setDefault(True)
        if not dlg.exec():
            return
        if target_dir:
            self.install_update(release, target_dir)
        else:
            QDesktopServices.openUrl(QUrl(RELEASES_PAGE_URL))
    @_manual_guard("安装更新")
    def install_update(self, release, target_dir):
        if self.worker or self.download_worker:
            return self.warn("任务仍在执行，请等待结束后再更新")
        self.set_busy(True)
        self.summary.setText(f"正在下载更新 v{release.version}…")
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        downloaded = []

        def task(emit):
            def on_progress(received, total):
                if total > 0:
                    emit("progress", int(received * 100 / total))
            downloaded.append(updater.download_update(release, progress=on_progress))

        worker = Worker(task)
        self.download_worker = worker

        def on_item(kind, value):
            if kind == "progress":
                self.progress.setValue(max(0, min(100, int(value))))

        def done():
            error = worker.error
            self.download_worker = None
            worker.deleteLater()
            if error:
                self.set_busy(False)
                self.progress.setRange(0, 1)
                self.progress.setValue(1)
                self.count()
                self.log(f"更新失败 · {error}")
                self.warn(error)
                return
            package_dir, staging_root = downloaded[0]
            try:
                updater.launch_windows_update(package_dir, staging_root, target_dir)
            except Exception as exc:
                self.set_busy(False)
                self.progress.setRange(0, 1)
                self.progress.setValue(1)
                self.count()
                self.warn(f"启动更新程序失败 · {exc}")
                return
            if self.scheduled_tick_timer is not None:
                self.scheduled_tick_timer.stop()
            if self.scheduled_engine is not None:
                self.scheduled_engine.stop()
            QApplication.quit()

        worker.item.connect(on_item)
        worker.finished.connect(done)
        worker.start()


class ScheduledTickWorker(QThread):
    completed = Signal(object, object)

    def __init__(self, window, engine, snapshot, *, skip_busy_only=False,
                 busy_plan_id="", trigger_now=None):
        super().__init__()
        self.window = window
        self.engine = engine
        self.snapshot = snapshot
        self.skip_busy_only = bool(skip_busy_only)
        self.busy_plan_id = busy_plan_id
        self.trigger_now = trigger_now

    def run(self):
        self.window._scheduled_thread_context.snapshot = self.snapshot
        try:
            if self.skip_busy_only:
                report = self.engine.tick(
                    self.trigger_now, skip_busy_only=True, busy_plan_id=self.busy_plan_id)
            else:
                report = self.engine.tick()
        except Exception as exc:
            self.completed.emit(None, exc)
        else:
            self.completed.emit(report, None)
        finally:
            self.window._scheduled_thread_context.snapshot = None


class ScheduledRunWorker(QThread):
    completed = Signal(object, object)

    def __init__(self, window, engine, plan_id, snapshot):
        super().__init__()
        self.window = window
        self.engine = engine
        self.plan_id = plan_id
        self.snapshot = snapshot

    def run(self):
        self.window._scheduled_thread_context.snapshot = self.snapshot
        try:
            outcome = self.engine.run_now(self.plan_id)
        except Exception as exc:
            self.completed.emit(None, exc)
        else:
            self.completed.emit(outcome, None)
        finally:
            self.window._scheduled_thread_context.snapshot = None


class ScheduledSyncDialog(QDialog):
    """定时自动同步：计划配置、预览、明确启用、运行状态与上次逐仓结果。"""

    def __init__(self, window, parent=None):
        super().__init__(parent if parent is not None else window)
        self.window = window
        self.engine = window.scheduled_engine
        self.current_plan_id = None
        self._new_plan_id = None
        self._previewed_state = None
        self._preview_text = ""
        self._auto_snapshot_ack = False
        self._updating = False
        self._run_in_progress = False
        self.setWindowTitle("定时自动同步")
        self.setModal(False)
        self.resize(1040, 860)
        self._build_ui()
        self._load_plans_into_combo()
        plans = list(self.engine.plans())
        if plans:
            self.plan_combo.blockSignals(True)
            self.plan_combo.setCurrentIndex(0)
            self.plan_combo.blockSignals(False)
            self._load_plan_into_form(plans[0])
        else:
            self.start_new_plan()
        self._refresh_error_state()
        self.refresh_status()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 18, 22, 16)
        layout.setSpacing(8)
        layout.addWidget(label("定时自动同步", "title"))
        self.notice_label = QLabel(scheduled.RUN_WHILE_OPEN_NOTICE)
        self.notice_label.setObjectName("scheduled_notice")
        self.notice_label.setWordWrap(True)
        self.notice_label.setStyleSheet(
            "background:#fff4d6;border:1px solid #e0b85c;border-radius:6px;padding:8px;color:#7a4b00;")
        layout.addWidget(self.notice_label)

        plan_row = QHBoxLayout()
        plan_row.addWidget(label("计划"))
        self.plan_combo = QComboBox()
        self.plan_combo.setMinimumWidth(360)
        self.plan_combo.currentIndexChanged.connect(self._on_plan_selected)
        plan_row.addWidget(self.plan_combo, 1)
        self.new_plan_button = button("新建计划", self.start_new_plan)
        self.disable_plan_button = button("停用计划", self.disable_plan)
        self.delete_plan_button = button("删除计划", self.delete_plan)
        plan_row.addWidget(self.new_plan_button)
        plan_row.addWidget(self.disable_plan_button)
        plan_row.addWidget(self.delete_plan_button)
        layout.addLayout(plan_row)

        self.error_label = label("", "hint")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet("color:#a12622;")
        self.error_label.hide()
        layout.addWidget(self.error_label)
        self.engine_error_label = label("", "hint")
        self.engine_error_label.setWordWrap(True)
        self.engine_error_label.setStyleSheet("color:#a12622;")
        self.engine_error_label.hide()
        layout.addWidget(self.engine_error_label)

        root_row = QHBoxLayout()
        root_row.addWidget(label("工作区"))
        self.root_edit = QLineEdit()
        self.root_edit.setPlaceholderText("计划根目录（默认当前工作区）")
        self.root_edit.textChanged.connect(self._invalidate_preview)
        self.root_edit.editingFinished.connect(self._root_changed)
        root_row.addWidget(self.root_edit, 1)
        self.choose_root_button = button("选择目录…", self.choose_root)
        self.current_root_button = button("当前工作区", self.use_current_root)
        root_row.addWidget(self.choose_root_button)
        root_row.addWidget(self.current_root_button)
        layout.addLayout(root_row)

        layout.addWidget(label("选择要同步的仓库（仅列出当前工作区未忽略仓库；已忽略、缺失或未选定仓库会在预览中提示）"))
        self.repo_list = QListWidget()
        self.repo_list.setMinimumHeight(96)
        self.repo_list.setMaximumHeight(150)
        self.repo_list.itemChanged.connect(self._invalidate_preview)
        layout.addWidget(self.repo_list)

        target_row = QHBoxLayout()
        target_row.addWidget(label("分支"))
        self.branch_edit = QLineEdit()
        self.branch_edit.textChanged.connect(self._invalidate_preview)
        target_row.addWidget(self.branch_edit, 1)
        target_row.addWidget(label("远端"))
        self.remote_edit = QLineEdit()
        self.remote_edit.textChanged.connect(self._invalidate_preview)
        target_row.addWidget(self.remote_edit, 1)
        target_row.addWidget(label("目标分支"))
        self.target_edit = QLineEdit()
        self.target_edit.setPlaceholderText("可选，默认同分支")
        self.target_edit.textChanged.connect(self._invalidate_preview)
        target_row.addWidget(self.target_edit, 1)
        layout.addLayout(target_row)

        schedule_row = QHBoxLayout()
        schedule_row.addWidget(label("调度方式"))
        self.kind_combo = QComboBox()
        self.kind_combo.addItem("按间隔（分钟）", "interval")
        self.kind_combo.addItem("每日固定时间", "daily")
        self.kind_combo.currentIndexChanged.connect(self._update_schedule_widgets)
        self.kind_combo.currentIndexChanged.connect(self._invalidate_preview)
        schedule_row.addWidget(self.kind_combo)
        self.interval_spin = QSpinBox()
        self.interval_spin.setRange(1, 10080)
        self.interval_spin.setValue(60)
        self.interval_spin.setSuffix(" 分钟")
        self.interval_spin.valueChanged.connect(self._invalidate_preview)
        schedule_row.addWidget(self.interval_spin)
        self.daily_edit = QLineEdit("09:00")
        self.daily_edit.setPlaceholderText("HH:MM，例如 09:30")
        self.daily_edit.setMaximumWidth(120)
        self.daily_edit.textChanged.connect(self._invalidate_preview)
        schedule_row.addWidget(self.daily_edit)
        schedule_row.addStretch()
        layout.addLayout(schedule_row)

        self.auto_snapshot_check = QCheckBox("自动快照再同步（启用前需确认风险；默认关闭）")
        self.auto_snapshot_check.toggled.connect(self._auto_snapshot_toggled)
        layout.addWidget(self.auto_snapshot_check)
        self.risk_label = label("", "hint")
        self.risk_label.setWordWrap(True)
        self.risk_label.setStyleSheet(
            "background:#fff0f0;border:1px solid #d98b8b;border-radius:6px;padding:8px;color:#8a1f1f;")
        self.risk_label.hide()
        layout.addWidget(self.risk_label)

        action_row = QHBoxLayout()
        self.preview_button = button("预览计划", self.preview_plan)
        self.save_button = button("保存计划", self.save_plan)
        self.enable_button = button("启用计划", self.enable_plan, primary=True)
        self.pause_button = button("暂停", self.pause_plan)
        self.resume_button = button("恢复", self.resume_plan)
        self.run_now_button = button("立即试跑", self.run_now)
        self.cancel_button = button("取消", self.close)
        for widget in (self.preview_button, self.save_button, self.enable_button,
                       self.pause_button, self.resume_button, self.run_now_button):
            action_row.addWidget(widget)
        action_row.addStretch()
        action_row.addWidget(self.cancel_button)
        layout.addLayout(action_row)

        self.preview_view = QTextEdit()
        self.preview_view.setReadOnly(True)
        self.preview_view.setMinimumHeight(130)
        self.preview_view.setPlaceholderText("点击「预览计划」查看计划摘要与执行前提示")
        layout.addWidget(self.preview_view)

        self.state_label = label("")
        self.state_label.setWordWrap(True)
        self.next_run_label = label("")
        self.last_run_label = label("")
        self.last_summary_label = label("")
        self.last_summary_label.setWordWrap(True)
        self.last_skip_label = label("")
        self.last_skip_label.setWordWrap(True)
        for widget in (self.state_label, self.next_run_label, self.last_run_label,
                       self.last_summary_label, self.last_skip_label):
            layout.addWidget(widget)
        self.feedback_label = label("")
        self.feedback_label.setWordWrap(True)
        layout.addWidget(self.feedback_label)

        layout.addWidget(label("上次逐仓结果"))
        self.results_tree = QTreeWidget()
        self.results_tree.setColumnCount(9)
        self.results_tree.setHeaderLabels(
            ["仓库", "分类", "动作", "原因", "建议", "详情", "提交", "时间", "触发"])
        self.results_tree.setRootIsDecorated(False)
        self.results_tree.setAlternatingRowColors(True)
        self.results_tree.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.results_tree.setMinimumHeight(120)
        header = self.results_tree.header()
        header.setSectionResizeMode(0, QHeaderView.Interactive)
        self.results_tree.setColumnWidth(0, 130)
        header.setSectionResizeMode(1, QHeaderView.Interactive)
        self.results_tree.setColumnWidth(1, 72)
        header.setSectionResizeMode(2, QHeaderView.Interactive)
        self.results_tree.setColumnWidth(2, 92)
        header.setSectionResizeMode(3, QHeaderView.Stretch)
        header.setSectionResizeMode(4, QHeaderView.Stretch)
        header.setSectionResizeMode(5, QHeaderView.Stretch)
        self.results_tree.setColumnWidth(6, 90)
        self.results_tree.setColumnWidth(7, 145)
        self.results_tree.setColumnWidth(8, 75)
        layout.addWidget(self.results_tree, 1)
        self._update_schedule_widgets()

    def _clear_preview(self, text):
        self._previewed_state = None
        self._preview_text = ""
        self.preview_view.setPlainText(text)

    def _invalidate_preview(self, *args):
        if self._updating:
            return
        self._previewed_state = None
        self._preview_text = ""
        self.preview_view.setPlainText("配置已修改，请重新点击「预览计划」核对摘要。")

    def _update_schedule_widgets(self, *args):
        kind = self.kind_combo.currentData() or "interval"
        self.interval_spin.setEnabled(kind == "interval")
        self.daily_edit.setEnabled(kind == "daily")

    def show_feedback(self, text, error=False):
        self.feedback_label.setText(str(text))
        color = "#a12622" if error else "#17654a"
        self.feedback_label.setStyleSheet(f"color:{color};")

    def _notify(self, text, *, error=False, log=True):
        self.show_feedback(text, error=error)
        if log:
            self.window.log("定时自动同步 · " + str(text))

    def _current_load_errors(self):
        errors = tuple(self.engine.load_errors or ())
        if not errors:
            try:
                errors = tuple(self.engine.store.load_errors or ())
            except Exception:
                errors = ()
        return errors

    def _refresh_error_state(self):
        errors = self._current_load_errors()
        if errors:
            self.error_label.setText("计划文件加载错误：\n" + "\n".join(errors))
            self.error_label.show()
        else:
            self.error_label.clear()
            self.error_label.hide()
        notes = []
        persist_error = getattr(self.engine, "persist_error", "")
        if persist_error:
            notes.append("持久化错误：" + persist_error)
        last_error = getattr(self.engine, "last_error", "")
        if last_error and last_error not in errors:
            notes.append("最近错误：" + last_error)
        if notes:
            self.engine_error_label.setText("\n".join(notes))
            self.engine_error_label.show()
        else:
            self.engine_error_label.clear()
            self.engine_error_label.hide()

    def _normalized_root_text(self):
        raw = self.root_edit.text().strip()
        if not raw:
            return ""
        try:
            path = Path(raw).expanduser()
        except (OSError, ValueError):
            return raw
        try:
            if path.is_absolute() and path.exists() and not path.is_symlink():
                path = path.resolve()
        except OSError:
            pass
        return os.path.normpath(str(path))

    def _default_branch_remote(self):
        root = self.window.root
        if root is not None:
            candidates = []
            for path, repo in sorted(self.window.repos.items(), key=lambda item: str(item[0])):
                try:
                    if (path == root or path.is_relative_to(root)) and path not in self.window.ignored:
                        candidates.append(repo)
                except (OSError, ValueError):
                    continue
            if candidates:
                repo = candidates[0]
                return repo.branch or "main", repo.remote or "origin", ""
        return "main", "origin", ""

    def _display_repo_key(self, key):
        return "根仓库(/)" if key == "." else key

    def _load_plans_into_combo(self, select_id=None):
        self._updating = True
        self.plan_combo.blockSignals(True)
        self.plan_combo.clear()
        plans = list(self.engine.plans())
        if not plans:
            self.plan_combo.addItem("（暂无已保存计划）", "")
        else:
            for plan in plans:
                state = "已暂停" if plan.paused else ("已启用" if plan.enabled else "未启用")
                self.plan_combo.addItem(
                    f"{plan.plan_id} · {Path(plan.root).name or plan.root} · {plan.branch} · {state}",
                    plan.plan_id)
            if select_id is not None:
                index = self.plan_combo.findData(select_id)
                if index >= 0:
                    self.plan_combo.setCurrentIndex(index)
        self.plan_combo.blockSignals(False)
        self._updating = False

    def _select_new_combo_item(self):
        self._updating = True
        self.plan_combo.blockSignals(True)
        index = self.plan_combo.findData("")
        if index < 0:
            self.plan_combo.addItem("新建计划（未保存）", "")
            index = self.plan_combo.count() - 1
        self.plan_combo.setCurrentIndex(index)
        self.plan_combo.blockSignals(False)
        self._updating = False

    def _on_plan_selected(self, index):
        if self._updating:
            return
        plan_id = self.plan_combo.itemData(index) or ""
        if not plan_id:
            self.start_new_plan()
            return
        plan = self.engine.get(plan_id)
        if plan is None:
            self._load_plans_into_combo()
            plans = list(self.engine.plans())
            if plans:
                self._load_plan_into_form(plans[0])
            else:
                self.start_new_plan()
            return
        self._load_plan_into_form(plan)

    def start_new_plan(self):
        self.current_plan_id = None
        self._new_plan_id = os.urandom(8).hex()
        self._select_new_combo_item()
        root_text = str(self.window.root) if self.window.root is not None else ""
        branch, remote, target = self._default_branch_remote()
        self._updating = True
        self.root_edit.setText(root_text)
        self.branch_edit.setText(branch)
        self.remote_edit.setText(remote)
        self.target_edit.setText(target)
        kind_index = self.kind_combo.findData("interval")
        if kind_index >= 0:
            self.kind_combo.setCurrentIndex(kind_index)
        self.interval_spin.setValue(60)
        self.daily_edit.setText("09:00")
        self.auto_snapshot_check.setChecked(False)
        self._updating = False
        self._auto_snapshot_ack = False
        self.risk_label.setText("")
        self.risk_label.hide()
        self._rebuild_repo_list(checked_keys=set())
        self._update_schedule_widgets()
        self._clear_preview("尚未预览当前计划配置；请点击「预览计划」核对摘要。")
        self._notify("已新建计划表单；保存后默认关闭，需预览并明确启用后才会运行", log=False)
        self.refresh_status()

    def _load_plan_into_form(self, plan):
        self.current_plan_id = plan.plan_id
        self._new_plan_id = None
        self._updating = True
        self.plan_combo.blockSignals(True)
        index = self.plan_combo.findData(plan.plan_id)
        if index >= 0:
            self.plan_combo.setCurrentIndex(index)
        self.plan_combo.blockSignals(False)
        self.root_edit.setText(plan.root)
        self.branch_edit.setText(plan.branch)
        self.remote_edit.setText(plan.remote)
        self.target_edit.setText(plan.target_branch)
        kind_index = self.kind_combo.findData(plan.schedule_kind)
        if kind_index >= 0:
            self.kind_combo.setCurrentIndex(kind_index)
        self.interval_spin.setValue(int(plan.interval_minutes))
        self.daily_edit.setText(plan.daily_time)
        self.auto_snapshot_check.setChecked(bool(plan.auto_snapshot))
        self._updating = False
        self._auto_snapshot_ack = False
        if plan.auto_snapshot:
            self.risk_label.setText(scheduled.AUTO_SNAPSHOT_RISK_NOTICE)
            self.risk_label.show()
        else:
            self.risk_label.setText("")
            self.risk_label.hide()
        self._rebuild_repo_list(checked_keys=set(plan.repos))
        self._update_schedule_widgets()
        self._clear_preview("尚未预览当前配置；请点击「预览计划」核对摘要。")
        self.refresh_status()

    def choose_root(self):
        start_dir = self._normalized_root_text() or (str(self.window.root) if self.window.root else "")
        raw = QFileDialog.getExistingDirectory(self, "选择定时同步工作区目录", start_dir)
        if not raw:
            return
        try:
            text = str(Path(raw).resolve())
        except OSError:
            text = raw
        self.root_edit.setText(text)

    def use_current_root(self):
        if self.window.root is None:
            self._notify("当前尚未选择并扫描工作区", error=True, log=False)
            return
        self.root_edit.setText(str(self.window.root))

    def _root_changed(self):
        if self._updating:
            return
        checked = set(self._checked_repo_keys())
        self._rebuild_repo_list(checked_keys=checked)
        self._invalidate_preview()

    def _repo_scope(self, root_text):
        if not root_text:
            return None, None
        try:
            root = Path(root_text)
        except (OSError, ValueError):
            return None, None
        scope = self.window._scheduled_scope_for(root)
        current_root = Path(self.window.root) if self.window.root is not None else None
        return scope, current_root

    def _repo_options(self, root_text):
        scope, current_root = self._repo_scope(root_text)
        options = []
        if scope is not None and current_root is not None:
            for key in scope.workspace_repos or ():
                path = current_root if key == "." else current_root / key
                repo = self.window.repos.get(path)
                if repo is not None:
                    text = f"{key}    {repo.branch} → {repo.remote}/{repo.target}"
                else:
                    text = key
                options.append((key, text))
        return options, scope, current_root

    def _rebuild_repo_list(self, preserve_keys=None, checked_keys=None):
        if checked_keys is None:
            checked = set(preserve_keys if preserve_keys is not None else self._checked_repo_keys())
        else:
            checked = set(checked_keys)
        root_text = self._normalized_root_text()
        options, scope, current_root = self._repo_options(root_text)
        available = {key for key, _text in options}
        ignored_paths = set(self.window.ignored)
        rows = list(options)
        for key in sorted(checked):
            if key in available:
                continue
            path = None
            if current_root is not None:
                path = current_root if key == "." else current_root / key
            if path is not None and path in ignored_paths:
                note = "（已忽略，执行时跳过）"
            elif root_text and scope is None:
                note = "（当前工作区作用域不可用）"
            else:
                note = "（当前工作区未发现，执行时跳过）"
            rows.append((key, f"{key}    {note}"))
        self._updating = True
        self.repo_list.blockSignals(True)
        self.repo_list.clear()
        for key, text in rows:
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, key)
            item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if key in checked else Qt.Unchecked)
            self.repo_list.addItem(item)
        self.repo_list.blockSignals(False)
        self._updating = False

    def _checked_repo_keys(self):
        keys = []
        for index in range(self.repo_list.count()):
            item = self.repo_list.item(index)
            if item.checkState() == Qt.Checked:
                key = item.data(Qt.UserRole)
                if key and key not in keys:
                    keys.append(str(key))
        return keys

    def _form_state(self):
        new_id = self._new_plan_id if self.current_plan_id is None else ""
        return (
            self.current_plan_id or "", new_id, self._normalized_root_text(),
            tuple(sorted(self._checked_repo_keys())),
            self.branch_edit.text().strip(), self.remote_edit.text().strip(),
            self.target_edit.text().strip(), self.kind_combo.currentData() or "interval",
            int(self.interval_spin.value()), self.daily_edit.text().strip(),
            bool(self.auto_snapshot_check.isChecked()),
        )

    def _build_draft_plan(self):
        root_text = self._normalized_root_text()
        if not root_text:
            raise scheduled.ScheduleError("请先选择工作区根目录")
        keys = self._checked_repo_keys()
        if not keys:
            raise scheduled.ScheduleError("请至少选择一个要同步的仓库")
        branch = self.branch_edit.text().strip()
        if not branch:
            raise scheduled.ScheduleError("请填写分支名")
        remote = self.remote_edit.text().strip()
        if not remote:
            raise scheduled.ScheduleError("请填写远端名")
        target_branch = self.target_edit.text().strip()
        kind = self.kind_combo.currentData() or "interval"
        interval = int(self.interval_spin.value())
        daily = self.daily_edit.text().strip()
        auto = bool(self.auto_snapshot_check.isChecked())
        existing = self.engine.get(self.current_plan_id) if self.current_plan_id else None
        if existing is not None:
            candidate = replace(
                existing, root=root_text, repos=tuple(keys), branch=branch, remote=remote,
                target_branch=target_branch, schedule_kind=kind,
                interval_minutes=interval, daily_time=daily, auto_snapshot=auto)
            return scheduled.validate_plan(candidate)
        plan_id = self._new_plan_id or os.urandom(8).hex()
        self._new_plan_id = plan_id
        return scheduled.new_plan(
            root=root_text, repos=keys, branch=branch, remote=remote,
            target_branch=target_branch, schedule_kind=kind,
            interval_minutes=interval, daily_time=daily,
            auto_snapshot=auto, enabled=False, paused=False, plan_id=plan_id)

    def _preview_summary(self, draft):
        keys = [self._display_repo_key(key) for key in draft.repos]
        lines = ["【计划预览】", f"工作区：{draft.root}",
                 f"仓库（{len(keys)} 个）：{'、'.join(keys)}",
                 f"分支：{draft.branch}",
                 f"远端：{draft.remote}",
                 f"目标分支：{draft.effective_target()}" + ("（同分支）" if not draft.target_branch else "")]
        if draft.schedule_kind == "interval":
            lines.append(f"调度方式：按间隔，每 {draft.interval_minutes} 分钟")
        else:
            lines.append(f"调度方式：每日 {draft.daily_time}（本机本地时间）")
        existing = self.engine.get(draft.plan_id) if self.current_plan_id else None
        now = float(self.engine.clock.now())
        if (existing is not None and existing.enabled and not existing.paused
                and existing.next_run_at is not None
                and (existing.schedule_kind, existing.interval_minutes, existing.daily_time)
                == (draft.schedule_kind, draft.interval_minutes, draft.daily_time)):
            lines.append(
                f"下次执行时间：{scheduled.format_local_time(existing.next_run_at, self.engine.local_time)}")
        else:
            try:
                probe = replace(
                    draft, enabled=True, paused=False,
                    anchor_at=(now if draft.schedule_kind == "interval" else draft.anchor_at),
                    next_run_at=None)
                next_at = scheduled.compute_next_run(probe, now, self.engine.local_time)
                if next_at is None:
                    lines.append("下次执行时间：未启用（需明确启用后开始计时）")
                else:
                    text = scheduled.format_local_time(next_at, self.engine.local_time)
                    if existing is not None and existing.enabled and not existing.paused:
                        lines.append(f"下次执行时间：按当前配置重排后的预计时间 {text}")
                    else:
                        lines.append(f"下次执行时间：启用后预计 {text}（保存后默认关闭，需明确启用后开始计时）")
            except Exception as exc:
                lines.append(f"下次执行时间：无法计算 · {exc}")
        if existing is None:
            lines.append("计划状态：新计划（保存后默认关闭，需预览并明确启用后才会运行）")
        else:
            state = "已暂停" if existing.paused else ("已启用" if existing.enabled else "未启用")
            lines.append(f"计划状态：{state}（计划编号 {existing.plan_id}）")
        if draft.auto_snapshot:
            lines.append("同步模式：自动快照再同步（需确认风险后生效）")
            lines.append("风险提示：" + scheduled.AUTO_SNAPSHOT_RISK_NOTICE)
        else:
            lines.append(
                "同步模式：默认只同步已提交内容（有未提交改动或未忽略产物时不会自动推送，不自动提交本地改动）")
        scope = None
        try:
            scope = self.window._scheduled_scope_for(Path(draft.root))
        except Exception:
            scope = None
        if scope is None:
            if self.window.scan_token is not None:
                reason = "工作区正在扫描，尚未完成"
            elif self.window.root is None:
                reason = "尚未选择并扫描当前工作区"
            else:
                try:
                    same = (os.path.normcase(os.path.normpath(str(self.window.root)))
                            == os.path.normcase(os.path.normpath(draft.root)))
                except Exception:
                    same = False
                if not same:
                    reason = f"计划根目录不是当前已扫描工作区（当前工作区：{self.window.root}）"
                else:
                    reason = "当前工作区尚未完成扫描"
            lines.append(f"作用域不可用：{reason}；执行时该计划将被跳过，请先切换到该工作区并扫描。")
        else:
            workspace_repos = set(scope.workspace_repos or ())
            ignored_paths = set(self.window.ignored)
            current_root = Path(self.window.root) if self.window.root is not None else Path(scope.root)
            ignored = []
            missing = []
            mismatches = []
            for key in draft.repos:
                path = current_root if key == "." else current_root / key
                if path in ignored_paths:
                    ignored.append(key)
                    continue
                if key not in workspace_repos:
                    missing.append(key)
                    continue
                repo = self.window.repos.get(path)
                if repo is not None and (repo.branch != draft.branch or repo.remote != draft.remote
                                         or repo.target != draft.effective_target()):
                    mismatches.append(f"{key} 当前 {repo.branch} → {repo.remote}/{repo.target}")
            if ignored:
                lines.append("已忽略仓库（执行时跳过）：" + "、".join(ignored))
            if missing:
                lines.append("当前工作区缺失或未就绪仓库（执行时跳过）：" + "、".join(missing))
            unselected = [key for key in sorted(workspace_repos) if key not in set(draft.repos)]
            if unselected:
                lines.append("未选定仓库（不会自动同步）：" + "、".join(unselected))
            if mismatches:
                lines.append("目标变化（执行时将跳过）：" + "；".join(mismatches))
        lines.append("运行期提示：" + scheduled.RUN_WHILE_OPEN_NOTICE)
        return "\n".join(lines)

    def preview_plan(self):
        try:
            draft = self._build_draft_plan()
        except scheduled.ScheduleError as exc:
            self._clear_preview("计划校验失败：\n" + str(exc))
            self._notify(f"计划校验失败 · {exc}", error=True)
            return None
        text = self._preview_summary(draft)
        self.preview_view.setPlainText(text)
        self._preview_text = text
        self._previewed_state = self._form_state()
        self._notify("已生成计划预览，请核对摘要后点击「启用计划」或「保存计划」")
        return draft

    def _ensure_auto_snapshot_ack(self):
        if not self.auto_snapshot_check.isChecked():
            return True
        if self._auto_snapshot_ack:
            return True
        self.risk_label.setText(scheduled.AUTO_SNAPSHOT_RISK_NOTICE)
        self.risk_label.show()
        answer = QMessageBox.question(
            self, "确认自动快照风险",
            scheduled.AUTO_SNAPSHOT_RISK_NOTICE + "\n\n确认使用自动快照再同步？",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
        if answer == QMessageBox.Yes:
            self._auto_snapshot_ack = True
            return True
        self._notify("未确认自动快照风险，已取消保存或启用", error=True)
        return False

    def _auto_snapshot_toggled(self, checked):
        if self._updating:
            return
        if not checked:
            self._auto_snapshot_ack = False
            self.risk_label.setText("")
            self.risk_label.hide()
            self._invalidate_preview()
            return
        self.risk_label.setText(scheduled.AUTO_SNAPSHOT_RISK_NOTICE)
        self.risk_label.show()
        if self._auto_snapshot_ack:
            self._invalidate_preview()
            return
        answer = QMessageBox.question(
            self, "确认自动快照风险",
            scheduled.AUTO_SNAPSHOT_RISK_NOTICE + "\n\n确认启用自动快照再同步？",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
        if answer == QMessageBox.Yes:
            self._auto_snapshot_ack = True
        else:
            self._auto_snapshot_ack = False
            self.auto_snapshot_check.blockSignals(True)
            self.auto_snapshot_check.setChecked(False)
            self.auto_snapshot_check.blockSignals(False)
            self.risk_label.setText("")
            self.risk_label.hide()
            self._notify("已取消启用自动快照模式", log=False)
        self._invalidate_preview()

    def _confirm_overwrite_if_needed(self):
        errors = self._current_load_errors()
        if not errors:
            return True
        self._refresh_error_state()
        text = (
            "计划文件加载时存在以下错误：\n" + "\n".join(errors)
            + "\n\n继续保存将覆盖原计划文件，原文件中无法读取或无效的计划将被丢弃。是否显式确认覆盖？")
        answer = QMessageBox.question(
            self, "确认覆盖计划文件", text,
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
        if answer != QMessageBox.Yes:
            self._notify("已取消覆盖带加载错误的计划文件，未保存或启用计划", error=True)
            return False
        return True

    def _apply_overwrite(self, draft, *, existing, enable):
        now = float(self.engine.clock.now())
        plans = {plan.plan_id: plan for plan in self.engine.plans()}
        if existing is None:
            if enable:
                candidate = replace(
                    draft, enabled=True, paused=False,
                    anchor_at=(now if draft.schedule_kind == "interval" else draft.anchor_at),
                    next_run_at=None)
                next_at = scheduled.compute_next_run(candidate, now, self.engine.local_time)
                candidate = replace(candidate, next_run_at=next_at)
            else:
                candidate = draft
            scheduled.validate_plan(candidate)
            plans[candidate.plan_id] = candidate
            target_id = candidate.plan_id
        else:
            candidate = draft
            cfg_fields = ("root", "repos", "branch", "remote", "target_branch",
                          "schedule_kind", "interval_minutes", "daily_time")
            config_changed = any(
                getattr(candidate, field) != getattr(existing, field) for field in cfg_fields)
            if config_changed and candidate.enabled and not candidate.paused:
                anchor = now if candidate.schedule_kind == "interval" else candidate.anchor_at
                candidate = replace(candidate, anchor_at=anchor)
                next_at = scheduled.compute_next_run(candidate, now, self.engine.local_time)
                candidate = replace(candidate, next_run_at=next_at)
            if enable and not candidate.enabled:
                candidate = replace(
                    candidate, enabled=True, paused=False,
                    anchor_at=(now if candidate.schedule_kind == "interval" else candidate.anchor_at),
                    next_run_at=None)
                next_at = scheduled.compute_next_run(candidate, now, self.engine.local_time)
                candidate = replace(candidate, next_run_at=next_at)
            scheduled.validate_plan(candidate)
            plans[existing.plan_id] = candidate
            target_id = existing.plan_id
        saved = self.engine.overwrite_plans(tuple(plans.values()))
        for plan in saved:
            if plan.plan_id == target_id:
                return plan
        raise scheduled.ScheduleError("覆盖保存后未找到计划")

    def _apply_plan_changes(self, draft, *, enable=False):
        existing = self.engine.get(self.current_plan_id) if self.current_plan_id else None
        if self._current_load_errors():
            return self._apply_overwrite(draft, existing=existing, enable=enable)
        if existing is None:
            saved = self.engine.add_plan(draft)
            if not enable:
                return saved
            try:
                return self.engine.enable(
                    saved.plan_id,
                    acknowledge_auto_snapshot=bool(draft.auto_snapshot and self._auto_snapshot_ack))
            except scheduled.ScheduleError:
                try:
                    self.engine.remove_plan(saved.plan_id)
                except scheduled.ScheduleError:
                    pass
                raise
        changes = {}
        for field_name in ("root", "repos", "branch", "remote", "target_branch",
                           "schedule_kind", "interval_minutes", "daily_time"):
            if getattr(draft, field_name) != getattr(existing, field_name):
                changes[field_name] = getattr(draft, field_name)
        if changes:
            existing = self.engine.update_config(existing.plan_id, **changes)
        if draft.auto_snapshot != existing.auto_snapshot:
            existing = self.engine.set_auto_snapshot(
                existing.plan_id, draft.auto_snapshot,
                acknowledged=bool(draft.auto_snapshot and self._auto_snapshot_ack))
        if enable and not existing.enabled:
            existing = self.engine.enable(
                existing.plan_id,
                acknowledge_auto_snapshot=bool(draft.auto_snapshot and self._auto_snapshot_ack))
        return self.engine.get(existing.plan_id) or existing

    def _save_or_enable(self, *, enable):
        try:
            draft = self._build_draft_plan()
        except scheduled.ScheduleError as exc:
            self._notify(f"计划校验失败 · {exc}", error=True)
            return False
        if enable:
            if self._previewed_state is None or self._previewed_state != self._form_state():
                self._notify("请先点击「预览计划」核对摘要并确认后再启用计划", error=True)
                return False
            summary = self._preview_text or self._preview_summary(draft)
            answer = QMessageBox.question(
                self, "确认启用定时自动同步",
                "确认启用以下定时计划？\n\n" + summary
                + "\n\n启用后仅在 RepoRelay 应用运行期间生效，退出应用后停止。",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
            if answer != QMessageBox.Yes:
                self._notify("已取消启用，未保存或启用计划", error=False)
                return False
        if not self._ensure_auto_snapshot_ack():
            return False
        if not self._confirm_overwrite_if_needed():
            return False
        try:
            saved = self._apply_plan_changes(draft, enable=enable)
        except scheduled.ScheduleError as exc:
            self._refresh_error_state()
            self._notify(f"保存计划失败 · {exc}", error=True)
            return False
        except Exception as exc:
            self._refresh_error_state()
            self._notify(f"保存计划异常 · {exc}", error=True)
            return False
        self.current_plan_id = saved.plan_id
        self._new_plan_id = None
        self._auto_snapshot_ack = bool(saved.auto_snapshot)
        self._updating = True
        self.root_edit.setText(saved.root)
        self._updating = False
        self._load_plans_into_combo(select_id=saved.plan_id)
        self._refresh_error_state()
        self._clear_preview("计划已保存；如需再次核对或启用，请重新点击「预览计划」。")
        self.refresh_status()
        if enable:
            if saved.paused:
                note = "计划已启用但当前为暂停状态，请点击「恢复」继续计时"
            else:
                next_text = (scheduled.format_local_time(saved.next_run_at, self.engine.local_time)
                             if saved.next_run_at is not None else "—")
                note = f"定时自动同步计划已启用 · {saved.plan_id} · 下次执行时间 {next_text}"
            self._notify(note)
        elif saved.enabled:
            next_text = (scheduled.format_local_time(saved.next_run_at, self.engine.local_time)
                         if saved.next_run_at is not None else "—")
            self._notify(f"计划已保存 · 已启用计划已按新配置重排，下次执行时间 {next_text}")
        else:
            self._notify("计划已保存（默认关闭，需预览并明确启用后才会运行）")
        return True

    def save_plan(self):
        return self._save_or_enable(enable=False)

    def enable_plan(self):
        return self._save_or_enable(enable=True)

    def _require_saved_plan(self, action):
        if not self.current_plan_id:
            self._notify(f"请先保存计划后再{action}", error=True)
            return None
        plan = self.engine.get(self.current_plan_id)
        if plan is None:
            self._notify(f"计划不存在，无法{action}", error=True)
            return None
        return plan

    def pause_plan(self):
        plan = self._require_saved_plan("暂停")
        if plan is None:
            return
        try:
            saved = self.engine.pause(plan.plan_id)
        except scheduled.ScheduleError as exc:
            self._notify(f"暂停失败 · {exc}", error=True)
            return
        self._load_plans_into_combo(select_id=saved.plan_id)
        self.refresh_status()
        self._invalidate_preview()
        self._notify(f"计划已暂停 · {saved.plan_id}；暂停期间不会执行，恢复后不补跑错过槽位")

    def resume_plan(self):
        plan = self._require_saved_plan("恢复")
        if plan is None:
            return
        try:
            saved = self.engine.resume(plan.plan_id)
        except scheduled.ScheduleError as exc:
            self._notify(f"恢复失败 · {exc}", error=True)
            return
        next_text = (scheduled.format_local_time(saved.next_run_at, self.engine.local_time)
                     if saved.next_run_at is not None else "—")
        self._load_plans_into_combo(select_id=saved.plan_id)
        self.refresh_status()
        self._invalidate_preview()
        self._notify(f"计划已恢复 · {saved.plan_id} · 下次执行时间 {next_text}")

    def disable_plan(self):
        plan = self._require_saved_plan("停用")
        if plan is None:
            return
        answer = QMessageBox.question(
            self, "确认停用定时计划",
            f"确认停用计划 {plan.plan_id}？停用后不再自动执行，已保存的运行记录会保留。",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
        if answer != QMessageBox.Yes:
            self._notify("已取消停用计划", log=False)
            return
        try:
            saved = self.engine.disable(plan.plan_id)
        except scheduled.ScheduleError as exc:
            self._notify(f"停用失败 · {exc}", error=True)
            return
        self._load_plans_into_combo(select_id=saved.plan_id)
        self.refresh_status()
        self._invalidate_preview()
        self._notify(f"计划已停用 · {saved.plan_id}")

    def delete_plan(self):
        plan = self._require_saved_plan("删除")
        if plan is None:
            return
        answer = QMessageBox.question(
            self, "确认删除定时计划",
            f"确认删除计划 {plan.plan_id}？删除后不再保留该计划配置与运行记录。",
            QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel)
        if answer != QMessageBox.Yes:
            self._notify("已取消删除计划", log=False)
            return
        try:
            self.engine.remove_plan(plan.plan_id)
        except scheduled.ScheduleError as exc:
            self._notify(f"删除失败 · {exc}", error=True)
            return
        self._load_plans_into_combo()
        plans = list(self.engine.plans())
        if plans:
            self._load_plan_into_form(plans[0])
        else:
            self.start_new_plan()
        self._notify(f"计划已删除 · {plan.plan_id}")

    def set_running(self, running):
        self._run_in_progress = bool(running)
        self.run_now_button.setEnabled(not self._run_in_progress)
        self.run_now_button.setText("立即试跑中…" if self._run_in_progress else "立即试跑")

    def run_now(self):
        plan = self._require_saved_plan("立即试跑")
        if plan is None:
            return
        try:
            draft = self._build_draft_plan()
        except scheduled.ScheduleError as exc:
            self._notify(f"计划校验失败 · {exc}", error=True)
            return
        saved_config = (
            plan.root, plan.repos, plan.branch, plan.remote, plan.target_branch,
            plan.schedule_kind, plan.interval_minutes, plan.daily_time, plan.auto_snapshot)
        draft_config = (
            draft.root, draft.repos, draft.branch, draft.remote, draft.target_branch,
            draft.schedule_kind, draft.interval_minutes, draft.daily_time, draft.auto_snapshot)
        if draft_config != saved_config:
            self._notify("当前表单有未保存的修改，请先保存计划后再立即试跑", error=True)
            return
        if self._run_in_progress:
            self._notify("立即试跑正在执行，请等待完成", error=True)
            return
        self.show_feedback("正在立即试跑，请稍候…")
        self.window.start_scheduled_run(plan.plan_id, self)

    def _populate_results(self, plan):
        self.results_tree.clear()
        if plan is None or not plan.last_results:
            item = QTreeWidgetItem(["暂无逐仓结果", "", "", "", "", "", "", "", ""])
            item.setFirstColumnSpanned(True)
            self.results_tree.addTopLevelItem(item)
            return
        last_batch = self.window.scheduled_last_batches.get(plan.plan_id)
        details = {}
        if last_batch is not None:
            for batch_item in last_batch.items:
                details[batch_item.repo_key] = batch_item
        run_time = (scheduled.format_local_time(plan.last_run_at, self.engine.local_time)
                    if plan.last_run_at is not None else "—")
        trigger = scheduled.TRIGGER_LABELS.get(plan.last_trigger, plan.last_trigger or "—")
        for entry in plan.last_results:
            key = str(entry.get("repo_key", ""))
            name = str(entry.get("name", key))
            category = str(entry.get("category", ""))
            action = str(entry.get("action", ""))
            reason = str(entry.get("reason", ""))
            suggestion = str(entry.get("suggestion", ""))
            commit = str(entry.get("commit", ""))
            batch_item = details.get(key)
            if batch_item is not None:
                detail = batch_item.detail
                item_time = (scheduled.format_local_time(batch_item.finished_at, self.engine.local_time)
                             if batch_item.finished_at else run_time)
            else:
                detail = "（重启后仅保留摘要，完整详情请在主窗口结果中心查看或重新试跑）"
                item_time = run_time
            item = QTreeWidgetItem([name, category, action, reason, suggestion, detail,
                                    commit, item_time, trigger])
            item.setToolTip(3, reason)
            item.setToolTip(4, suggestion)
            item.setToolTip(5, detail)
            self.results_tree.addTopLevelItem(item)

    def refresh_status(self):
        self._refresh_error_state()
        plan = self.engine.get(self.current_plan_id) if self.current_plan_id else None
        if plan is None:
            self.state_label.setText("计划状态：尚未保存（默认关闭）")
            self.next_run_label.setText("下次执行时间：未启用")
            self.last_run_label.setText("上次执行时间：尚无执行记录")
            self.last_summary_label.setText("上次摘要：无")
            self.last_skip_label.setText("")
            self._populate_results(None)
            return
        if plan.paused:
            state = "已暂停"
        elif plan.enabled:
            state = "已启用"
        else:
            state = "未启用"
        mode_text = "自动快照再同步" if plan.auto_snapshot else "仅同步已提交内容"
        self.state_label.setText(f"计划状态：{state} · {mode_text} · 根目录 {plan.root}")
        if plan.enabled and not plan.paused and plan.next_run_at is not None:
            next_text = scheduled.format_local_time(plan.next_run_at, self.engine.local_time)
        elif plan.paused:
            next_text = "已暂停"
        else:
            next_text = "未启用"
        self.next_run_label.setText("下次执行时间：" + next_text)
        if plan.last_run_at is not None:
            trigger = scheduled.TRIGGER_LABELS.get(plan.last_trigger, plan.last_trigger or "—")
            last_text = scheduled.format_local_time(plan.last_run_at, self.engine.local_time)
            self.last_run_label.setText(f"上次执行时间：{last_text} · 触发方式：{trigger}")
        else:
            self.last_run_label.setText("上次执行时间：尚无执行记录")
        self.last_summary_label.setText("上次摘要：" + (plan.last_summary or "无"))
        if plan.last_skip_reason:
            when = (scheduled.format_local_time(plan.last_skip_at, self.engine.local_time)
                    if plan.last_skip_at is not None else "—")
            self.last_skip_label.setText(f"最近跳过：{plan.last_skip_reason}（{when}）")
        else:
            self.last_skip_label.setText("")
        self._populate_results(plan)

    def closeEvent(self, event):
        if self.window.scheduled_dialog is self:
            self.window.scheduled_dialog = None
        super().closeEvent(event)


if __name__ == "__main__":
    app = QApplication(sys.argv)
    app.setStyle("Fusion")
    app.setStyleSheet(CSS)
    window = Window(sys.argv[1] if len(sys.argv) > 1 else "")
    window.show()
    sys.exit(app.exec())
