# RepoRelay · 表格右键操作菜单规格

2026-12-19 · 目标版本 0.19.0 · 配套规格：[row-actions.md](row-actions.md)

## 1. 目标

为主表格所有行（仓库行、非仓库目录行、清单缺失/关联行）增加统一的右键菜单，并与第 5 列「⋯」按钮共用同一份菜单构造逻辑，方便快速打开资源管理器/Finder、VS Code、复制完整路径及执行仓库操作。

## 2. 功能设计

### 2.1 `open_in_file_manager(path)`（`relay.py`）
- 校验 `path` 为存在的目录且非符号链接/重解析点（`not target.is_dir() or linked(target)` 抛中文 `Stop`）。
- 跨平台无 `shell=True`：
  - Windows：`subprocess.Popen(["explorer.exe", str(target)], ...)`（带 `CREATE_NO_WINDOW`）；
  - macOS：`subprocess.Popen(["open", str(target)], ...)`；
  - Linux：定位 `xdg-open`，缺失抛中文 `Stop`。
- 捕获 `(OSError, ValueError)` 转为中文 `Stop`。

### 2.2 右键菜单与「⋯」共享构造（`app.py`）
- 主表格开启 `self.table.setContextMenuPolicy(Qt.CustomContextMenu)`，连接 `customContextMenuRequested` 到 `self.show_row_context_menu(pos)`。
- 仅在 `row >= 0`（有效行）时弹出，并按行定位 `(kind, key, ext_owner)`（通过 `self.rows` / `self.folders` / `self.catalog_rows` 查询）。
- 菜单项（与「⋯」按钮共享 `self._populate_row_menu(...)`）：
  - **在资源管理器中显示**（Windows）/ **在 Finder 中显示**（macOS）/ **在文件管理器中打开**（Linux）；目录不存在（如清单缺失项）时禁用；
  - **在 VS Code 中打开**；目录不存在时禁用；
  - **复制完整路径**（写入系统剪贴板并记录日志；跨盘未指定位置的缺失项无本地路径时禁用）；
  - *仓库行*：`重新扫描此仓库`、`完成合并（提交）`（`MergePending`）、`放弃合并（保留改动）`（`MergeConflict`/`MergePending`）、`编辑此仓规则…`（符合 `_eligible_for_rules`）；
  - *非仓库目录行*：`项目建仓…`（调用 `self.setup_project(path, allow_external=bool(ext_owner))`）；
  - *清单缺失行*：`克隆此仓库…`（调用 `self.choose_restore(self.book, [entry], single=True)`）；
  - 分隔线 + `从列表移除`（外部项目） / `忽略（本机隐藏）`（工作区内项目）。

## 3. 验收入口

- `test_relay.py`：`open_in_file_manager` 校验跨平台参数列表、无 `shell=True`、目录不存在抛 `Stop`。
- `test_app.py`：
  - 验证主表格 `contextMenuPolicy() == Qt.CustomContextMenu`；
  - 分别对仓库行、非仓库目录行、清单缺失行构建右键菜单并校验菜单项（资源管理器/Finder、VS Code、复制完整路径、项目建仓/克隆、忽略/移除）及 `open_in_file_manager` / `open_in_vscode` / 剪贴板复制调用。
- 全量回归：`~/.venvs/reporelay/bin/python -m py_compile *.py && git -c core.whitespace=cr-at-eol diff --check && ~/.venvs/reporelay/bin/python -m unittest -v`。
- 发版：按 RepoRelay 规则提交、打 `v0.19.0` 标签并推送触发 GitHub Actions `Windows Release`。
