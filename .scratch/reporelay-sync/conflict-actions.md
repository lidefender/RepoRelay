# RepoRelay · 合并冲突弹窗操作增强规格

2026-12-19 · 目标版本 0.17.0 · 配套规格：[pull-snapshot.md](pull-snapshot.md)

## 1. 目标

在「合并冲突」汇总弹窗中保留默认的原生合并现场（`MERGE_HEAD`），并为每个冲突仓库提供两个直接操作按钮：
1. **在 VS Code 中打开**：直接用 VS Code 打开该仓库根目录，方便人工解决冲突；
2. **放弃合并（保留改动）**：安全执行放弃合并，**确保本地提交（含拉取前快照）、未跟踪文件、已忽略文件以及未提交改动都不会丢失**。

## 2. 功能与安全设计

### 2.1 `open_in_vscode(path)`（`relay.py`）
- 校验 `path` 为存在的目录且非符号链接/重解析点（允许 `path` 本身为真实解析后的目录）。
- 跨平台定位 VS Code（不经 `shell=True`，直接参数列表调用，安全处理中文与空格路径）：
  - 优先 `shutil.which("code")`（Windows 兼容 `code.cmd`）；
  - macOS 次选 `/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code`（若不存在则回退 `open -a "Visual Studio Code" <path>`）；
  - Windows 次选常见安装目录（`%LOCALAPPDATA%\Programs\Microsoft VS Code\bin\code.cmd`、`%ProgramFiles%\Microsoft VS Code\bin\code.cmd`）；
  - 未找到时抛出中文 `Stop("未检测到 VS Code（code 命令），请先安装或手动打开目录")`；启动采用非阻塞 `subprocess.Popen`（Windows 附带 `CREATE_NO_WINDOW`）。

### 2.2 `safe_abort_merge(repo_path)`（`relay.py`）
- **前置校验**：
  - `repo_path` 必须是有效 Git 工作区且存在 `.git/MERGE_HEAD`（兼容关联工作树/git-dir 路径，通过 `git rev-parse --git-path MERGE_HEAD` 定位，避免硬编码 `.git/MERGE_HEAD` 失效）；
  - 记录当前 `HEAD`（合并前的本地提交，含自动快照），并确认 `git rev-parse --verify HEAD` 有效。
- **零丢失安全保护（核心不变量）**：
  - 严禁调用 `git reset --hard` 或 `git clean -fd`！
  - 执行 `git merge --abort` 前，检查 `git status --porcelain=v1 -z`：
    1. 收集所有 **未合并项**（`DD/AU/UD/UA/DU/AA/UU`）以及 **已修改/已暂存的非冲突跟踪文件**；
    2. 对其中 **在工作区实际存在且为常规文件** 的项（不含符号链接），按相对路径备份一份当前工作区快照至 `<git_dir>/reporelay-merge-backup-<时间戳>[-N]/`（POSIX 目录 `0o700`；若没有任何需要备份的文件则不创建空目录）；
    3. 备份完成后调用 `git merge --abort`；
    4. 若 `git merge --abort` 失败（例如某非冲突文件阻止回退），**绝不强行重置**，原样保留现场与备份目录并返回明确错误原因与备份路径；
    5. 成功后复核：`.git/MERGE_HEAD` 已消失、`HEAD` 仍等于合并前的本地提交（若不符则报错提示），并返回结构化结果 `AbortResult(head, backup_dir, preserved_untracked)`：
       - 若有备份且存在冲突文件手工修改或未提交改动，提示备份目录路径（如 `<git_dir>/reporelay-merge-backup-...`）供核对找回；
       - 若发现 `git merge --abort` 前存在**非冲突已跟踪文件的未提交改动**且 `abort` 后被重置回 `HEAD`，明确从备份目录提示或自动恢复这些未冲突文件（仅当该文件未出现在冲突列表且 `HEAD` 与备份内容不同时，避免误覆盖）。
       - **未跟踪文件与已忽略文件**全程原样保留。

### 2.3 冲突弹窗界面（`app.py` 的 `Window.report_conflicts`）
- 保留每个冲突仓库的名称、冲突文件列表和快照提示；
- 为每个冲突仓库提供独立卡片/行及两个按钮：
  - **在 VS Code 中打开**（调用 `open_in_vscode(path)`，失败时弹窗提示并记日志）；
  - **放弃合并（保留改动）**（弹出二次确认说明“将回到合并前提交，保留本地快照、未跟踪文件与未提交改动，并将冲突/已改文件备份到 `.git/reporelay-merge-backup-...`”；确认后执行 `safe_abort_merge(path)`，成功后更新该行状态、禁用该行的放弃合并按钮、记录日志并提示重新扫描恢复勾选）；
- 底部保留 **知道了** 关闭按钮（并提示处理完成后点击「重新扫描」）。

## 3. 验收入口与测试

- `test_relay.py`：
  1. `open_in_vscode`：模拟 `shutil.which("code")` 验证无 `shell=True`、正确传含空格中文路径；未找到 VS Code 时抛中文 `Stop`；目录不存在时抛 `Stop`。
  2. `safe_abort_merge`：
     - 冲突状态下存在 **本地快照提交 + 未跟踪文件 + 已忽略文件 + 冲突文件手工编辑 + 非冲突跟踪文件未提交修改**：放弃合并后 `MERGE_HEAD` 消失、`HEAD` 仍为合并前本地快照、未跟踪与已忽略文件内容不变、非冲突未提交修改**保留在工作区**、冲突文件手工编辑备份在 `<git_dir>/reporelay-merge-backup-*` 中完整可查！
     - 无 `MERGE_HEAD` 时抛出明确 `Stop`。
- `test_app.py`（离屏 Qt）：
  - 冲突弹窗包含 **在 VS Code 中打开** 与 **放弃合并（保留改动）** 按钮；
  - 模拟 `open_in_vscode` 验证点击传入正确冲突仓库路径；
  - 模拟确认放弃合并后，实际清除 `MERGE_HEAD`、保留本地快照与未跟踪文件、更新弹窗按钮与主日志。
- 全量回归：`~/.venvs/reporelay/bin/python -m py_compile *.py && git -c core.whitespace=cr-at-eol diff --check && ~/.venvs/reporelay/bin/python -m unittest -v`。
- 发版：按 RepoRelay 项目规则，`0.17.0` 全量回归通过后提交、打 `v0.17.0` 标签并推送触发 GitHub Actions `Windows Release`。
