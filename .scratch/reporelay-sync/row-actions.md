# RepoRelay · 工具栏与每行项目操作优化规格

2026-12-19 · 目标版本 0.18.0 · 配套规格：[conflict-actions.md](conflict-actions.md)

## 1. 目标

1. 优化主界面顶部按钮布局：将原先拥挤在一行的 10 个控件拆分为「状态与选择行」+「规则与同步操作行」，保证最小宽度下清晰不挤压（0.18.0 基线为 810px；0.26.0 目录显示区布局优化后最小窗口为 800×600，见 [catalog-display.md](catalog-display.md)）。
2. 将表格第 5 列升级为 **「操作」**：每个项目行提供 **「重扫」**（单独重新扫描该仓库）和 **「⋯」更多操作** 菜单（按状态动态显示），彻底解决「本地处理完冲突或放弃合并后仍锁死无法勾选」以及「关闭弹窗/重启后没有冲突操作入口」的问题。

## 2. 功能设计

### 2.1 `relay.py`
- 新增 `MergePending(Stop)`：当 `.git/MERGE_HEAD` 存在但 `git ls-files --unmerged` 为空时由 `merge_issue()` 抛出（保持 `MergeConflict` 仅用于仍有未合并文件的真实冲突，避免 `report_conflicts()` 误报）。
- 新增 `finish_merge(repo_path) -> str`：
  - 校验目录非链接且存在 `MERGE_HEAD`（通过 `rev-parse --path-format=absolute --git-path MERGE_HEAD` 定位）；
  - 校验 `git ls-files --unmerged -z` 为空（仍有冲突文件则抛 `MergeConflict`）；
  - 校验工作区无冲突标记且已暂存；调用 `git -c core.editor=true merge --continue` 生成合并提交（失败时保留现场并抛出明确原因）；
  - 核对 `MERGE_HEAD` 已消失后返回新 `HEAD` 哈希。

### 2.2 顶部工具栏布局（`app.py`）
- 保留全部既有控件属性名和文案（`self.summary`、`self.ignored_button`、`self.edit_rules_button`、`self.rules_button`、`self.snapshot_button`、`self.sync_button`、`self.sync_menu_button`、`全选`、`清空`、`一键拉取`、`预览并推送`）：
  - **第 1 行（状态与选择）**：`summary` · 弹性留白 · `已忽略 (N)` · `全选` · `清空`
  - **第 2 行（工具与同步）**：`编辑规则` · `同步规则` · 弹性留白 · `保存当前快照` · `一键拉取` · `预览并推送` · `一键同步 ▾`

### 2.3 每行操作列（表格第 5 列「操作」，宽度 132px）
- **仓库行（就绪 / 错误 / 冲突 / 待提交合并）**：
  - 紧凑水平布局包含 **「重扫」** 按钮与 **「⋯」** 下拉菜单按钮（保留 `ignore`/`remove` 直接从「⋯」菜单触发，并保留原有 `self.table.cellWidget(row, 5)` 可点击体验）。
  - **「⋯」菜单项**（按仓库当前状态动态启用/显示）：
    - `重新扫描此仓库`
    - `在 VS Code 中打开`
    - `完成合并（提交）`（仅当处于 `MergePending` 时显示）
    - `放弃合并（保留改动）`（仅当处于 `MergeConflict` 或 `MergePending` 时显示）
    - `编辑此仓规则…`（仅当位于工作目录内且非根仓/同级/外部/工作树时显示，直接打开 `RuleEditorDialog` 定位到该仓 `CLAUDE.md`）
    - 分隔线 + `从列表移除`（外部项目）或 `忽略（本机隐藏）`（工作区内项目）
- **非仓库目录行**：保持第 1 列 `项目建仓`，第 5 列提供 `在 VS Code 中打开`（若需要）或 `⋯` 含 `在 VS Code 中打开` + `忽略`/`移除`。
- **清单缺失行**：保留原有 `克隆` 与 `忽略`。

### 2.4 单仓重新扫描（`Window.rescan_single(path)`）
- 若后台任务在运行（`self.worker`），提示稍后再试；
- 对单个仓库原地调用 `inspect(path)`（不清空其他行的勾选、状态和日志！）：
  - **扫描成功**：
    - 更新 `self.repos[path] = repo`、更新分支/远端列、重新安装凭证下拉菜单（`install_menu(repo)`）；
    - 若已加载 `self.book` 清单且存在匹配项，校验 `manifest.same_remote(repo.url, entry.url)`；匹配则状态设为 `已关联 · 就绪` 并恢复可勾选（`Qt.ItemIsEnabled | Qt.ItemIsSelectable | Qt.ItemIsUserCheckable`、`Qt.Checked`）；不匹配则按冲突拦截锁定并移出 `self.repos`；
    - 无冲突项时状态设为 `就绪`（绿色），恢复可勾选（`Qt.Checked`）；
  - **扫描失败（含 `NoRemote` / `MergeConflict` / `MergePending` / `Stop`）**：
    - 从 `self.repos` 移出，取消勾选并禁用复选框，刷新状态列与 tooltip（红色），更新行内 `⋯` 菜单（显示对应的冲突处理项或 `绑定并发布`）；
  - 完成后刷新 `self.count()` 并记录一行日志（`【<名称>】单仓重扫 · ...`）。
- **冲突弹窗联动**：在 `report_conflicts()` 中点「放弃合并（保留改动）」成功后，**自动调用 `self.rescan_single(repo_path)`**（原地恢复可勾选状态，无需手动再点全局「重新扫描」）；在行内菜单完成合并或放弃合并后同样自动调用 `self.rescan_single(repo_path)`。

## 3. 验收入口与测试

- `test_relay.py`：
  - `merge_issue()` 在无 unmerged 文件但仍有 `MERGE_HEAD` 时返回 `MergePending`（不是 `MergeConflict`）；
  - `finish_merge()` 在冲突未解决时拒绝，在冲突已解决且暂存后成功生成合并提交并清除 `MERGE_HEAD`；无 `MERGE_HEAD` 时抛 `Stop`。
- `test_app.py`（离屏 Qt）：
  - 冲突状态下：点击弹窗「放弃合并（保留改动）」后自动原地重扫，**该仓库复选框立刻恢复可选并重新回到 `self.repos`**；
  - 冲突已解决并 `git add`（`MergePending`）时：单仓「重扫」识别为 `合并待提交`，行内 `⋯` 菜单提供 `完成合并（提交）`，执行后自动重扫并恢复可勾选；
  - 手动解决并提交后，单独点击该行「重扫」即可恢复勾选，**不影响其他行的勾选状态**。
- 兼容检查：核对既有 `test_ignore_and_restore` / `test_add_and_remove_external_directory_projects` 是否依赖第 5 列直接是「忽略」/「移除」按钮，若依赖需一并对齐或通过辅助方法保留兼容。
- 全量回归：`~/.venvs/reporelay/bin/python -m py_compile *.py && git -c core.whitespace=cr-at-eol diff --check && ~/.venvs/reporelay/bin/python -m unittest -v`。
