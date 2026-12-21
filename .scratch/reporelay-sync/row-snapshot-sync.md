# RepoRelay · 单项目保存快照与快照并同步规格

2026-12-21 · 目标版本 0.21.0 · 状态 已完成离线验收 · 配套规格：[row-actions.md](row-actions.md)、[context-menu.md](context-menu.md)、[sync-ignore.md](sync-ignore.md)

## 1. 目标

在主表格每个仓库行的单独操作菜单（第 5 列「⋯」下拉按钮与整行右键菜单，共享 `_populate_row_menu()`）中新增两个单项目操作：

1. **保存此仓快照**：仅对当前这一行仓库执行本地快照预览与提交（不拉取、不推送、不操作其他仓库）。
2. **保存此仓快照并同步**：仅对当前这一行仓库执行本地快照预览、按需提交、合并远端与推送核对（不操作其他仓库）。

## 2. 功能设计

### 2.1 行操作菜单（`app.py`）
- 在 `_populate_row_menu(menu, kind, key, *, ext_owner=None)` 的 `kind == "repo" and local_path is not None` 分支中，置于分隔线后仓库操作区顶部（紧挨 `重新扫描此仓库` 之前）新增两项：
  - `保存此仓快照` → 调用 `self.snapshot_single(local_path)`
  - `保存此仓快照并同步` → 调用 `self.sync_with_snapshot_single(local_path)`
- 启用条件：
  - `ready = local_path in self.repos`；
  - 仓库已扫描就绪时启用；处于 `NoRemote`、游离 HEAD、`MergeConflict`、`MergePending`、地址不匹配等未就绪状态时可见但禁用（`setEnabled(False)`），避免用户找不到入口，同时防止对异常仓库发起操作；
  - 冲突解决/放弃或单仓重扫恢复就绪后，因 `⋯` 菜单在 `aboutToShow` 时重填、右键菜单即时构造，两项自动恢复启用。
- 非仓库目录行（`kind == "folder"`）与清单缺失行（`kind == "catalog"`）不显示这两项。
- 保持第 5 列宽度（132px）及「重扫」+「⋯」双按钮布局不变，不破坏 810px 最小窗口宽度和既有测试。

### 2.2 单仓执行方法（`app.py`）
- 新增 `Window.snapshot_single(self, path)`：
  - 若 `self.worker` 正在运行，提示 `任务仍在执行，请等待结束后再操作` 并返回；
  - 若 `not self.root or path not in self.repos`，提示 `该仓库当前未就绪，请先处理状态或重新扫描` 并返回；
  - 调用 `self.operate("快照预览", preview_snapshot, paths=[path])`。
- 新增 `Window.sync_with_snapshot_single(self, path)`：
  - 若 `self.worker` 正在运行，提示 `任务仍在执行，请等待结束后再操作` 并返回；
  - 若 `not self.root or path not in self.repos`，提示 `该仓库当前未就绪，请先处理状态或重新扫描` 并返回；
  - 调用 `self.operate("同步快照预览", lambda r, c, k: preview(r, c, k, sync=True, take_snapshot=True), paths=[path])`。

### 2.3 行为不变量与边界
- **独立于主表复选框勾选状态**：即使目标仓库当前未勾选、或有其他多个仓库被勾选，单仓操作只处理 `[path]`，不提交、不拉取、不推送其他仓库，且不改动其他行的勾选状态。
- **完整复用预览确认与安全保护**：
  - 复用 `operate()` → `approve()` → `confirm()` 预览确认边界（取消不会提交、合并或推送；无合规改动或已最新时不弹确认框并记录日志）；
  - 复用 `children = [*self.boundaries, *self.worktrees]` 父子仓库与关联工作树路径保护、多账号凭证 `self.accounts.identity()`、本地/远端二次复核及 `report_conflicts()` 冲突汇总与单仓暂停逻辑；
  - 执行完成后通过 `refresh_repo(path)` 原地更新 `self.repos[path]` 的最新 `HEAD`，仅更新当前行第 4 列状态与底部日志。
- **适用仓库范围**：所有进入 `self.repos` 的独立仓库行（含工作区内子仓、根仓、外部目录仓库等）均可单仓操作。

## 3. 验收入口与测试

- `test_app.py`（离屏 Qt）：
  - 多仓库场景（至少 2 个独立仓库，均存在本地修改，且目标仓库**未勾选**、另一仓库**已勾选**）：
    - 校验仓库行 `⋯` / 右键菜单包含 `保存此仓快照` 与 `保存此仓快照并同步` 且启用；非仓库行与清单缺失行不包含这两项；未就绪仓库行（如冲突/无远端）两项存在且禁用；
    - 触发未勾选目标仓的 `保存此仓快照`（先验证取消不提交，再确认保存）：仅目标仓生成本地提交、远端不推送；另一已勾选仓库工作区保持未提交；所有行勾选状态不变；
    - 触发目标仓的 `保存此仓快照并同步`：仅目标仓提交本地快照并推送到远端；另一已勾选仓库既不提交也不推送；所有行勾选状态不变；
    - 触发目标仓 `保存此仓快照并同步` 遇到远端冲突时，仅暂停并取消勾选目标仓，不影响其他仓库。
- 全量回归与语法检查：
  - `~/.venvs/reporelay/bin/python -m py_compile *.py`
  - `git -c core.whitespace=cr-at-eol diff --check`
  - `~/.venvs/reporelay/bin/python -m unittest -v`
- 版本与发版：
  - `version.APP_VERSION` 升至 `0.21.0`，同步更新 `README.md`、`docs/开发状态.md`、`docs/开发记录.md`；
  - 全量回归通过后提交代码、打 `v0.21.0` 标签并推送远端触发 GitHub Actions `Windows Release`。
