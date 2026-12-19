# RepoRelay · 过期工作树扫描与清理工具规格

2026-12-19 · 目标版本 0.20.0 · 配套规格：[worktrees.md](worktrees.md)

## 1. 目标

在菜单栏 **工具 → 清理过期工作树…** 提供独立窗口，扫描当前工作区下各独立仓库的关联工作树（linked worktrees），自动勾选「一周以上（默认 7 天）无操作且工作区干净」或「目录已失效（prunable）」的工作树，经用户确认后安全清理，**不删除主仓库、不删除分支或提交历史**。

## 2. 功能设计

### 2.1 核心模块 `worktrees.py`
- **扫描范围**：接收主窗口收集的独立仓库列表（`self.repos` + `self.boundaries` + `self.root` 若为 Git 仓库），去重并跳过自身就是关联工作树或符号链接的目录。
- **解析 `git worktree list --porcelain`**：
  - 始终跳过主工作区（第一条，且二次核验 `wt_path.resolve() != repo_path.resolve()` 与 `git_dir != git_common_dir`）。
  - 提取每条关联工作树的：`repo_path`、`wt_path`、`head`、`branch`（无分支时标注 `游离 HEAD`）、`locked`（含原因）、`prunable`（含原因）、`exists`（`wt_path.is_dir()`）。
- **状态与最后操作时间**（仅对 `exists and not prunable`）：
  - `dirty_count`：通过 `git status --porcelain=v1 -z --ignore-submodules=none`（**不传 `-uno`**，确保未跟踪草稿文件也被检出！）统计未提交与未跟踪条目数。
  - `last_activity_ts`：取以下最大值（任一获取失败跳过不中断）：
    1. 最新提交时间：`git log -1 --format=%ct`；
    2. 工作树 Git 元数据（`git_dir/HEAD`、`git_dir/index`、`git_dir`）的 `mtime`；
    3. 工作树目录本身及内部文件的最新 `mtime`（`os.walk` 跳过 `.git`、`node_modules`、`__pycache__`、`bin`、`obj`、`build`、`dist`、`.venv`，并设文件遍历上限避免超大目录卡顿，如 2000 个文件）。
  - `idle_days`：`(now - last_activity_ts) / 86400`。
- **自动勾选判定 `is_auto_selected(entry, days=7)`**：
  - `locked == True` → 不可自动勾选（且界面禁选）；
  - `prunable == True` 或 `not exists` → 自动勾选（失效记录）；
  - `dirty_count > 0` → **不自动勾选**（突出提示 `有 N 项未提交改动`，防止误删草稿）；
  - `idle_days >= days` 且 `dirty_count == 0` → **自动勾选**。
- **安全清理 `remove_worktree(entry, *, force_dirty=False)`**：
  - 二次校验 `entry.wt_path.resolve() != entry.repo_path.resolve()` 且非 `locked`；
  - 若 `prunable` 或目录已不存在：按具体仓库执行 `git worktree prune --expire now`（仅清理已不存在的工作树元数据，不碰任何磁盘目录）；
  - 若目录存在：
    - 先再次检查 `is_worktree(entry.wt_path)` 和 `dirty_count`；
    - 若存在未提交/未跟踪改动且 `force_dirty=False`：拒绝并抛明确中文 `Stop`；
    - 否则执行 `git worktree remove <wt_path>`（仅 `force_dirty=True` 时追加 `--force`）；
  - **不删除任何分支或提交**。

### 2.2 界面 `worktree_ui.py` 与菜单接线（`app.py`）
- 菜单栏 **工具 → 清理过期工作树…** 打开 `WorktreeCleanDialog(self, Worker, repo_paths)`（不依赖必须先勾选仓库，复用 `KeyWizard` / `DshPackDialog` 独立后台线程模式）。
- 顶部：空闲天数阈值（`QSpinBox`，默认 `7` 天，范围 `1..365`；变更即按新阈值重新计算自动勾选）、`重新扫描`、`全选安全项`、`清空`。
- 表格列：`所属仓库`（含复选框）、`工作树路径`、`分支 / HEAD`、`最后操作时间`、`空闲天数`、`状态`（`干净` / `有 N 项未提交改动` / `已锁定` / `目录已失效`）。
- 表格支持右键菜单（`在资源管理器/Finder 中显示`、`复制路径`）。
- 点击 **清理勾选工作树 (N)**：
  - 若勾选项中包含 `dirty_count > 0` 的工作树，额外弹出醒目二次确认列出这些含未提交改动的工作树路径，确认后才传 `force_dirty=True`；
  - 执行结束后显示汇总（已清理 / 失败详情），自动重新扫描工作树列表，并将汇总写入主窗口日志；关闭窗口时若扫描有变化提示/自动更新主窗口 `self.worktrees`。

## 3. 验收入口与测试

- `test_worktrees.py`（全临时 Git 仓库）：
  1. 扫描多仓库关联工作树（含主工作区排除、正常关联工作树、游离 HEAD 工作树、已删除目录的 `prunable` 失效工作树、`git worktree lock` 锁定工作树）。
  2. 空闲时间与自动勾选：模拟 10 天前提交且干净的工作树自动勾选；最近 1 天修改的工作树（即使提交在 10 天前）**不自动勾选**；10 天前但有未跟踪/未提交改动的工作树**不自动勾选**；锁定工作树不自动勾选。
  3. 安全清理：干净过期工作树成功移除且原分支与提交保留；有未提交改动的工作树在 `force_dirty=False` 时被拒绝、文件完好；`prunable` 失效工作树成功 prune 清理。
- `test_app.py`（离屏 Qt）：
  - 菜单栏 **工具** 下存在 **清理过期工作树…**；
  - 打开 `WorktreeCleanDialog` 扫描真实临时仓库，验证过期干净工作树被自动勾选、脏工作树默认未勾选，点击确认清理后工作树成功移除并刷新列表。
- 全量回归：`~/.venvs/reporelay/bin/python -m py_compile *.py && git -c core.whitespace=cr-at-eol diff --check && ~/.venvs/reporelay/bin/python -m unittest -v`。
- 发版：按 RepoRelay 规则提交、打 `v0.20.0` 标签并推送触发 GitHub Actions `Windows Release`。
