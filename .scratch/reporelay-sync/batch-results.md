# RepoRelay 0.24.0 · 远程多仓同步逐仓结果与预览失败统一报告加固

状态：规格预审已完成，离线实现与全量回归通过，待 PR 合入。目标版本 `0.24.0`。

**用户边界（覆盖项目默认发版规则）**：本次只开发、提交并开 PR，不打 tag、不发布 Release、不触发 `Windows Release` 工作流（`workflow_dispatch` 也不运行），不实际同步/拉取/推送/修改用户真实仓库，不迁移规则文件。

## 1. 背景与问题

`app.py` 的预览与执行是两轮 `operate()`：预览阶段结束后 `approve()` 只把有改动/待推/待拉的仓库交给执行阶段，执行阶段调用 `start()` 会清空 `self.events`。当前实现存在以下问题：

- `finish()` 只按执行阶段的 `self.events` 输出“共 N 个仓库，未完成 M 个”，预览阶段被跳过/失败的仓库不在 N 与 M 中；推送/保存快照的最终汇总完全不包含预览失败。
- `operate()` 仅在 `title == "同步"` 时从进入执行前的 `self.events` 统计 `preview_failures`；`done()` 仅在该值非零时输出“本次同步共 …”。`synchronize_with_snapshot` 因为执行阶段标题也是“同步”，目前已有该行，但 `finish()` 的“同步结束 · 共 … 未完成 …”仍只计执行阶段；推送、保存快照没有该行；全部预览失败或没有可执行计划时根本不进入执行阶段，也没有阶段区分汇总。
- `docs` 与 `CONTEXT.md` 要求“同批预览失败和执行失败都要报告”“不能把部分成功当成全部完成”，当前汇总与日志语义不一致，用户无法从最终汇总确认整批未完成仓库数。

## 2. 本次范围与行为要求

### 2.1 批量操作最终汇总（核心）

覆盖批量操作：**保存快照**、**预览并推送**、**一键同步**、**一键提交本地快照并同步**、**一键拉取**。

- 批量执行结束后，最终汇总必须同时计入预览阶段未完成（异常）与执行阶段未完成（异常/冲突）的仓库。
- 最终汇总明确区分预览失败数与执行失败数，并给出整批涉及的仓库总数；全部成功时不得误报失败。
- 保留逐仓可查能力：表格第 4 列状态、底部逐仓日志（含失败原因）必须保留，不得被汇总覆盖或吞掉；预览失败仓的表格状态与日志不被执行阶段覆盖；成功仓不被标为未完成。
- 兼容现有断言与文案语义：`本次同步共 1 个仓库未完成` 语义与现有测试保留；取消预览时“未提交、合并或推送”等日志语义保持不变；取消不得产生提交、合并或推送；保留“没有可保存的本地改动”“没有可同步的内容”“没有可推送的内容”子串。
- “一键拉取”没有预览阶段，按执行结果如实汇总（保持原格式“拉取结束 · 共 N 个仓库，未完成 M 个”，不出现“预览失败”字样）；独立仓库失败/冲突不阻断其他仓库，部分成功不得显示为全部完成。
- 保持中文界面文案与现有命名风格，不改无关发布流程与规则文件。

### 2.2 逐仓结果汇总实现方案

- `Window.__init__` 初始化 `self.preview_events = {}`；`Window.start()` 增加可选参数（如 `preview_events=None`），每次启动操作（预览/扫描/恢复/规则/单仓等）都重置，避免跨操作残留。
- `Window.operate()` 增加可选 `preview_events=None`；移除按 `title == "同步"` 嗅探 `self.events` 的逻辑。`approve()` 确认后发起执行阶段前做 `dict(self.events)` 快照副本传入；预览阶段不传。
- 抽出统一计数 helper（例如 `batch_counts()`）：执行失败 = 当前 `self.events` 中异常（含 `MergeConflict` / `MergePending`）数量；预览失败 = `self.preview_events` 中异常数量；仓库总数 = 预览事件与执行事件的并集；无预览上下文时总数/失败仅看执行事件。
- `finish()` 日志：
  - 有预览上下文（执行阶段）且 `未完成总数 > 0`：`{title}结束 · 共 {total} 个仓库，未完成 {preview_failed + exec_failed} 个（预览失败 {preview_failed} 个，执行失败 {exec_failed} 个）`。
  - 全部成功（未完成总数 == 0）或无预览上下文（预览阶段、拉取、扫描等）：保持原格式 `{title}结束 · 共 {total} 个仓库，未完成 {failed} 个`，不误报失败。
- `done()` 对 `title == "同步"` 且未完成总数 > 0 时输出 `本次同步共 {total} 个仓库未完成（预览失败 {preview_failed} 个，执行失败 {exec_failed} 个）`（覆盖仅执行失败；全成功不输出；计数与 finish 共用 helper）。`report_conflicts()` 继续负责冲突弹窗与暂停状态；注意日志顺序为 finish 行 → 本次同步行 → 冲突弹窗，不假定该行最后一行。
- `approve()` 无计划分支（全部预览失败、仅已是最新或只有排除项）：
  - 保留原日志“没有可保存的本地改动/没有可同步的内容/没有可推送的内容”，若预览失败数 > 0，追加一行阶段区分汇总：`本批共 {N} 个仓库，未完成 {P} 个（预览失败 {P} 个，执行失败 0 个）`；`N` 为预览事件数，`P` 为异常数；全成功/无失败时不追加。
  - 取消预览分支保持原取消日志，不进入执行、不提交/合并/推送。
- `operate` 中 `is_preview` 仍按 `preview_modes` 判断；直接调用 `approve` 的现有测试（`test_preview_prioritizes_active_changes_pushes_and_pulls`）不设置 `preview_events`，实现保持兼容。

### 2.3 核心保护逐项验证与补测

在隔离临时 Git 仓库（含中文/空格路径、多仓、父子嵌套）中逐项验证；发现真实缺陷一并修复并补测：

1. **中文界面推送预览**：逐仓列出新增/修改/删除文件、已有待推提交数、待拉提交数（同步类预览）、排除项及原因（Git 忽略、超过 10 MiB 大文件、密钥/私钥、二进制、链接、构建目录、新顶层目录等）；取消不产生提交/推送。
   - “一键同步（不自动提交）”按 README 现有设计只列已有待推/待拉状态，不列未提交改动与排除项；预览内容验收针对“预览并推送”“保存快照”“一键提交本地快照并同步”及同步预览的状态行。
   - 现状确认真实缺陷：`relay._untracked` 用 `--exclude-standard` 与 `--exclude=<OUTPUT>` 提前过滤，未跟踪 Git 忽略项、OUTPUT 构建目录、code 根仓被忽略新顶层目录不会出现在 `plan.skipped`；提示“默认不列出”与 README“一并列出排除项”冲突。本轮修复：
     - 保留现有正常未跟踪/已跟踪条目处理，新增只读枚举（不逐个 stat/遍历海量产物）：Git 忽略项用 `git ls-files -z --others --ignored --exclude-standard --directory [scope]`（目录折叠）；构建目录用 `git ls-files -z --others --exclude-standard --directory [scope]` 后按 `OUTPUT` 路径分量筛选；`[scope]` 与 `_untracked` 保持一致。
     - 不把目录条目交给 `reason()`；Git 忽略项直接给“Git 忽略”，构建目录项直接给“构建产物或压缩包”。保留 `reason()` 现有分类与优先顺序（Git 忽略优先）。
     - code 根仓（`tracked is not None`）沿用 scope 过滤：不展开未跟踪顶层目录内部；非忽略新顶层目录沿用现有“新顶层目录，请用「项目建仓」独立管理”；被忽略的顶层目录以“Git 忽略”列出一次；避免重复。
     - 嵌套独立仓库/关联工作树：若条目等于或位于 `children`（app 传入 boundaries+worktrees）路径内则从新增忽略条目中剔除，避免与独立仓库语义冲突；正常未跟踪路径/工作树目录本身不进入忽略条目。
     - 新增条目按名字去重并保持确定性顺序（追加排序）；保留在 `plan.skipped` 中，接受与现有 skipped 相同的“预览后变化则重新预览”保守比较语义（`save_snapshot`/`publish` 的 `current != plan` 不变）。不新增 `Plan` 字段以兼容现有位置构造与 `SimpleNamespace(skipped=[])`。
     - 同步更新 `app.py` 确认框提示（“默认不列出”改为“不会提交，预览中列为跳过项”）与 README 行为说明；更新现有 `test_preview_and_sync`、`test_image_push_and_pull_snapshot` 的 `skipped` 精确断言并新增忽略/构建/code 顶层/children 过滤用例。
2. **忽略与边界**：忽略项目从主列表隐藏、不参与批量同步/清单导出/恢复/登记，但仍是父仓路径保护边界；不改变磁盘文件、Git 跟踪状态或 `.gitignore`；恢复显示不触发克隆。
   - 现状确认真实缺陷：`match_code()` → `project_ui.mapping()` 只读取静态 `lidefender-code.json` children，不检查 `parent.ignored`，被忽略项目仍可能出现在“匹配 code 子仓库…”导出的分支清单中。本轮修复：`mapping()` 跳过 `(parent.root / rel) in parent.ignored` 的条目（或在 `match_code` 传入过滤后的 choices），并补测试。`save_manifest` 的 selected 导出路径继续依赖隐藏行，补断言。
   - 补强现有 `test_ignore_and_restore` 断言：磁盘文件、`git ls-files`/`git write-tree`、`.gitignore` 不变；忽略缺失项不出现在恢复候选；恢复显示不克隆；两个清单导出入口都不含忽略项。
   - 新增隔离测试：父仓 R 内嵌套仓 C 被忽略后仍在 `boundaries`，远端新增/合并写入 C 路径时父仓仍报“重叠”并保留现场，不覆盖 C 文件。
3. **大文件保护**：单文件超过 10 MiB（10,485,760 字节）排除，等于上限可纳入；常见图片按扩展名豁免二进制判断但仍受大小/路径/密钥检查；已暂存排除项或部分暂存阻止该仓自动提交；不改写历史。补齐非图片边界（正好 10,485,760 可纳入、+1 排除）、图片扩展名大小写/路径（构建目录）/密钥（密钥文件内容与受保护路径）/超限组合、已暂存排除项与部分暂存阻止自动提交且 `write-tree`/HEAD/暂存区不变、既有历史未被重写断言。
4. **逐仓隔离**：一个仓库冲突/失败/预览失败不影响其他独立仓库；冲突仓库暂停保留现场并汇总。补测多仓同批中预览失败 + 执行失败 + 成功并存，成功仓仍完成、失败仓保留原因。

### 2.4 新增/扩展测试要求

- 新增离屏 Qt 测试覆盖“预览失败 + 执行失败同时出现”的**推送（prepare）**、**保存快照（snapshot_only）**、**同步（synchronize 与/或 synchronize_with_snapshot）**最终汇总：精确断言“共 N 个仓库，未完成 M 个（预览失败 A 个，执行失败 B 个）”与同步的“本次同步共 …”行、各仓第 4 列状态、底部逐仓日志失败原因、成功仓结果；不依赖真实用户仓库/网络。
  - 预览失败构造：push/sync/sync_snapshot 用 origin 指向不存在的本地 bare 路径使 fetch 失败；保存快照/快照阶段用已暂存排除项或部分暂存触发“已暂存的排除项/部分暂存”。按模式选择，不能假设 preview_snapshot 会 fetch。
  - 执行失败构造：`patch("app.confirm", side_effect=...)` 在预览完成、执行开始前对 planned 仓做本地 Git 操作（改文件触发“预览后文件或暂存区变化”，或暂存新文件触发“预览后暂存区变化”）；同步真实冲突用本地裸仓分叉（类似 `conflict_batch`，需关闭冲突弹窗），不用 chmod/pre-receive hook 等 POSIX-only 手段，保证 Windows CI 兼容。每个克隆仓设置 user.name/user.email。
- 覆盖全成功 0 失败（精确断言无“预览失败/执行失败”非零/无“未完成 0 个”误报）、全预览失败或部分预览失败且其余无改动（不进入执行阶段仍输出阶段区分汇总）、取消预览（push/snapshot/sync/sync_snapshot 原有取消日志且无提交/合并/推送）。
- 扩展 `conflict_batch` 断言同步/拉取冲突时的阶段汇总与“本次同步共 …”；拉取汇总不含“预览失败”字样。
- 覆盖中文界面预览确认框逐仓新增/修改/删除、已有待推提交数、待拉提交数、排除项及原因（Git 忽略、超过 10 MiB、密钥/私钥、二进制、链接、构建目录、新顶层目录）及取消无副作用。
- 优先扩展现有 `test_app.py` 用例结构；按操作拆分 2–4 个测试方法或复用仓库搭建，避免拖长全量回归。测试使用临时本地裸仓与 Qt 离屏模式。

## 3. 在线更新与旧版升级只读核查

只读核查 `updater.py`、`app.py` 检查/下载/安装流程、`build_win.py`、`.github/workflows/release.yml`、`version.py` 与 GitHub Release；不修改 Release、不执行更新、不触发工作流。结论写入 `docs/开发状态.md` 的“待验证”说明：

- 最新 Release `v0.23.2` 的 `version.json` 与 `RepoRelay-win64.zip` 存在，`version.json` 中的 sha256 `130f52c8bb0a4cc53814f41c9fae80e884cc5bc3f3d39d18149c9071c897e9bb` 与 GitHub API 资产 digest 及实际下载 zip 的 sha256 一致；zip 实际内容为 `RepoRelay/syntecRepoRelay.exe` 与 `RepoRelay/_internal/`。
- 已核对 `v0.15.0`、`v0.16.0`、`v0.17.0`、`v0.18.0`、`v0.19.0`、`v0.23.1`、`v0.23.2` 的 `version.json` 内 sha256 与 GitHub 资产 digest 逐项一致；`v0.15.0` tag 源码的 `build_win.py`/`updater.py` 已使用 `RepoRelay/syntecRepoRelay.exe`，`v0.15.0` zip 实际内容已下载核对；`v0.16.0`–`v0.19.0` 为核对其 tag 源码约定与 Release 资产摘要，未逐个下载 zip 验证内部条目；`v0.23.2` 实际下载核对。
- 现状偏差：`v0.14.0` 无 Git tag/GitHub Release（主程序改名提交 `49089f8` 位于 `0.14.0` 提交 `cd0841e` 之后）；`v0.20.0`–`v0.23.0` 存在 tag 但 Actions 发布工作流失败、无对应 Release；`v0.15.0`–`v0.19.0`、`v0.23.1`、`v0.23.2` 有 Release 且摘要一致。可自动升级的已发布版本起点为 `v0.15.0`（不是 `v0.14.0`）；`v0.13.1` 及更早旧客户端期望 `RepoRelay/RepoRelay.exe`，检查到新版本后下载新包会因“更新包中未找到 RepoRelay.exe”安全失败并清理 staging，脚本不修改现有客户端，需手动下载解压一次（README 已说明）。
- 未发现需要 0.24.0 修改的 updater/app 更新流程真实缺陷；不改发布流程。Windows 实机与真实 GitHub 在线更新仍待实机验证，不标为已验收。

## 4. 文档与版本

- `version.py`：`APP_VERSION = "0.24.0"`。
- `docs/开发状态.md`：补 `0.23.1`、`0.23.2` 历史条目与 `0.24.0` 当前状态；增加在线更新/旧版升级“待验证”说明（注明只读核查来源与日期）。
- `docs/开发记录.md`：补 `0.23.1`、`0.23.2` 历史条目（依据提交 `2f31533`、`93b3e10`）与本轮预审、改动、实际验证（命令、总数/通过/跳过/耗时、新增测试要点）。
- `README.md`：行为/用法变化处小幅更新（预览列出 Git 忽略/构建目录跳过项、忽略不参与匹配 code 清单导出），保持中文与既有结构，并补充本规格链接。
- `CONTEXT.md`：必要时小幅补充批量结果汇总/预览排除展示不变量，不改规则文件。

## 5. 验收条件

1. 上述 5 类批量操作最终汇总同时覆盖预览失败与执行失败，计数正确、区分阶段（全成功不误报），无计划/取消/拉取语义符合要求；预览排除项与原因符合 2.3.1；忽略不参与批量同步/两入口清单导出/恢复/登记且仍是父仓边界；大文件与暂存保护、逐仓隔离通过验证。
2. 新增/扩展离屏 Qt 测试与 relay/project_ui 测试通过；全量回归命令：
   - `~/.venvs/reporelay/bin/python -m py_compile *.py`
   - `git -c core.whitespace=cr-at-eol diff --check`
   - `QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v`
3. 在线更新与旧版升级核查结论写入文档，未修改 Release / 未触发工作流 / 未实际操作真实用户仓库。
4. 提交仅包含 RepoRelay 仓库预期文件，提交信息具体；推送分支并创建 PR；不合并、不打 tag、不发布。

## 6. 规格预审记录

- 预审时间：2026-12-27。预审范围：AGENTS.md/CLAUDE.md 第 5 节、CONTEXT.md、README.md、docs/开发状态.md、docs/开发记录.md、`.scratch/reporelay-sync/{batch-results,spec,sync-ignore,pull-snapshot,root-directories,row-snapshot-sync}.md`，`app.py`、`relay.py`、`project_ui.py`、`updater.py`、`build_win.py`、`release.yml`、`version.py` 及 `test_app.py`/`test_relay.py`/`test_updater.py` 相关测试与 GitHub Release 只读信息。
- 审查来源：环境无 `spawn_teammate`，按 AGENTS.md 第 5 节降级派发只读 `subagent`（名称 `spec-reviewer`，独立上下文，仅返回审查意见，未修改任何文件）。
- 审查结论：规格方向正确；确认核心汇总问题、预览忽略/构建目录缺口、match_code/mapping 忽略导出缺口与在线更新核查事实；提出 B1–B7 需在编码前定案。
- 处理决定（已纳入 2.1–2.4）：
  - B1 全预览失败/无可执行计划：采纳，`approve` 无计划分支在存在预览失败时追加阶段区分汇总，保留原“没有可…内容”与逐仓跳过原因；取消预览日志不变。
  - B2 finish/done 契约：采纳，全成功保持原格式不追加括号；`done` 仅在同步执行批次未完成总数 > 0 时输出“本次同步共 …”；计数抽公共 helper；`preview_events` 由 `approve` 做 `dict` 副本传入并在每次 `start` 重置、`__init__` 初始化；`operate` 不再按标题嗅探旧事件；兼容直接调用 `approve` 的测试；总数为预览/执行并集。
  - B3 忽略/构建条目：采纳实施而非保留现状；使用 `--ignored --exclude-standard --directory` 与不带 OUTPUT 排除的 `--others --directory` 分别枚举，避免逐个 stat；目录不交给 `reason()`；沿用 code scope；children 内条目过滤；去重排序；保留在 `plan.skipped` 并接受保守比较语义；更新提示/README/现有精确断言与新用例；原因文案沿用现有“Git 忽略”“构建产物或压缩包”等。
  - B4 验收范围：采纳，明确“一键同步（不自动提交）”不列未提交改动/排除项，预览内容验收针对保存快照/预览并推送/提交快照并同步；验收条件补 2.3 各项。
  - B5 忽略导出/父仓边界：采纳，修复 `project_ui.mapping` 过滤 ignored 路径；补两入口导出、磁盘/Git/.gitignore 不变、恢复不克隆、父仓重叠保护实测。
  - B6 Qt 测试注入：采纳，改用 `app.confirm` side_effect 在预览后执行前做本地 Git 操作制造执行失败；预览失败用本地不存在 bare 路径或已暂存排除项；同步真实冲突沿用本地裸仓分叉与冲突弹窗关闭；不使用 POSIX-only hook。
  - B7 发版规则/文档：采纳，用户边界已在规格顶部明确覆盖 AGENTS 默认发版规则；补齐 0.23.1/0.23.2 历史与本轮记录，在线更新结论标“待验证”。
  - 边界建议：表格第 4 列/逐仓日志原因保留、拉取无预览原格式、取消/无计划原日志、测试性能拆分、Plan 兼容均已纳入；未发现需修改 updater/发布流程的真实缺陷。
- 未决冲突：无。
