# RepoRelay · 失败仓库重试规格

2026-12-27 · 目标版本 0.24.0 · 状态：已实现并合并（PR #4），与 P0③ 大文件检查接入协同通过全量离线回归

## 1. 用户需求

在批量操作出现部分失败时，用户可以从逐仓结果中对单个失败仓库重试，或选择「仅重试失败仓库」。重试应沿用这批操作的原始模式：保存快照、推送、同步、快照并同步。用户可先处理仓库状态，再按原模式重新预览；重试不是后台自动重放。

## 2. 验收条件

- 单仓重试只选择对应失败仓库；「仅重试失败仓库」只选择当前结果中失败的仓库，不纳入成功、无需同步、跳过或冲突仓库。
- 重试保留原操作模式（保存快照、推送、同步、快照并同步），不能把某一模式隐式转换成另一种操作。
- 每次重试前重新读取仓库状态和远端状态，并生成新的预览；向用户展示预览并要求确认后，才执行有副作用的操作。
- 重试只处理被选中的失败仓库，不重复处理先前成功或已无需同步的仓库。即使失败原因随后消失，已成功的仓库也不因批量重试再次提交或推送。
- 不自动重试未解决的冲突；结果应提示用户先人工解决冲突，再重新预览和确认。
- 通过重读状态与重新预览避免重复提交、重复推送。已提交或已是最新的仓库不得重复提交；远端已包含的提交不得重复推送。
- 重试结果逐仓回写同步结果中心，并更新对应状态、原因、建议、详情和批次总数；文案使用简体中文，原因应说明失败点，建议说明下一步，详情保留可诊断信息。
- 执行中应避免对同一仓库重复发起并行重试；完成、失败或冲突后显示准确结果，不将局部成功显示为整批成功。

## 3. 实现阶段边界与协作

- P0② 实现阶段不实际操作用户真实仓库、不迁移规则、不发布、不推送分支、不创建 tag 或 Release；本规格现记录后续合并与集成状态，具体仓库操作依后续任务授权执行。
- 与 P0① 同步结果中心配合：复用逐仓结果与批次总数的数据结构，并让重试后的结果更新原批次对应仓库。
- 与 P0③ 已提交大文件检查共存：每次重试均重新执行适用的推送前检查；被大文件检查暂停的仓库不能绕过确认或检查直接重放。
- 测试使用隔离临时 Git 仓库与 Qt 离屏环境，覆盖部分失败后的单仓/批量失败重试、成功仓不重复处理、状态变化、冲突拦截及结果总数更新。
- `version.py` 统一使用 `0.24.0`。
- 实现 worker 在修改代码前仍须按项目规则完成规格预审；本文件定义目标与验收，不替代实现前预审。

## 4. 实现方案与接口/状态流（P0②）

### 4.1 入口与控件

- `SyncResultCenter` 在表头下方增加「仅重试失败仓库」按钮与中文提示标签 `retry_hint`；树控件第 6 列为「操作」（前 5 列 `仓库 / 分类 / 阶段 / 原因 / 建议` 与详情跨列子项保持不变，占位项与详情子项同步扩为 6 列）。
  - 失败行（`RESULT_FAILED`）：第 6 列放置「重试」按钮，点击调用 `Window.retry_failed_item(path)`。
  - 冲突行（`RESULT_CONFLICT`）：第 6 列显示「需人工处理冲突」静态提示与 tooltip（先人工解决或完成/放弃合并，再重新预览，不会自动重试）。
  - 成功 / 无需同步 / 跳过行：第 6 列留空，不提供自动重试入口。
  - 无批次、空批次、无失败、忙碌或等待确认时批次按钮禁用，`retry_hint` 与 tooltip 给出对应中文原因（例如「当前没有失败仓库可重试」「当前没有失败仓库可重试；冲突仓库需先人工解决，再重新预览和确认」「任务执行中或等待确认，暂不可重试」）。
  - `SyncResultCenter` 构造器新增可选只读回调 `on_retry_failed`、`on_retry_item`（默认 None，保持可独立实例化）；提供 `set_busy(busy)` 统一刷新按钮启用状态与提示。点击回调只做校验/警告/发起 operate，不直接修改批次。
- `Window.retry_failed_batches()`：批次级入口；取当前 `batch_result.items` 中 `category == RESULT_FAILED` 的项（去重），无失败时给出中文警告不启动 worker。
- `Window.retry_failed_item(path)`：单仓入口；按当前 `batch_result` 重新查找结果项（不信任按钮创建时的旧对象）；仅接受 `RESULT_FAILED`；冲突项提示人工处理且不启动 worker；成功/无需同步/跳过项提示仅失败仓库可重试。
- `Window.set_busy(busy)` 同步更新 `self.busy` 与 `result_center.set_busy(busy or self.confirming)`；`panel`/菜单禁用保持原行为。`Window.__init__` 新增 `self.busy = False`、`self.confirming = False`。
- `Window.invalidate()` 后 `self.root` 可能为 None、`batch_result` 仍保留；重试入口先校验 `self.root` 与 `batch_result.root`，不满足时给出中文警告返回，不访问 `self.name()`。

### 4.2 原模式与状态流

- 原模式以 `BatchResult.mode` 为准（`snapshot` / `push` / `sync` / `sync_snapshot`）；若 `batch.mode` 不是合法预览模式，单仓入口才回退到该结果项合法的 `item.mode`；仍无效则中文警告返回。批量入口要求 `batch.mode` 合法。
- 重试统一调用 `operate_mode(mode, paths=选中失败路径, batch_target=batch, repo_states=..., preview_errors=...)`，经现有 `MODE_PREVIEW_TITLES`、`PREVIEW_ACTIONS`、`operate → start → approve → confirm → 执行` 完整流程，不直接重放旧 Plan，也不直接调用 `publish`/`save_snapshot`；每次重试都会重新执行完整的 `preview_snapshot`/`preview`（snapshot 模式按原有约定不 fetch），推送模式会再次检查待推送历史中的大文件。`_external_fields` 扩展分类点保持不变。
- 重试前在主线程对每个选中路径重新读取状态（不沿用失败时的旧 `Repo`/旧预览）：
  1. 路径在 `self.ignored`：中文失败原因（仓库已被忽略，请先在「已忽略」中恢复显示并重新扫描），建议恢复显示并重扫。
  2. 目录不存在 / 不是目录：中文失败原因（仓库目录不存在或路径不是目录），建议确认路径后重扫。
  3. 路径不在 `self.rows`（已不在当前列表，例如外部项目被移除或重扫后消失）：中文失败原因，建议重新扫描工作区；避免把无对应表格行的 Repo 写入 `self.repos` 导致 `select`/`refresh_keys`/`report_conflicts` 异常。
  4. `inspect(path)` 抛 `MergeConflict`/`MergePending`：保留异常类型进入预览失败通道，结果按「冲突（预览阶段）」回写并提示人工处理，不继续合并、不丢弃合并现场。
  5. `inspect(path)` 其他异常：包装为中文 `Stop("无法读取仓库状态 · {原因}")`，保留原始诊断信息在预览结果/详情中。
  6. 有效路径：将新 `inspect` 得到的 `Repo` 放入 `repo_states`，本次 operate 用其覆盖旧 `self.repos` 映射并用于凭证 identity；预览/执行仍重新校验。
- `operate` 新增可选参数 `repo_states=None`、`preview_errors=None`：
  - `repos = self.repos.copy(); repos.update(repo_states or {})`，并对 `preview_errors` 路径从本次 `repos` 移除。
  - `identities` 只为不在 `preview_errors` 的路径构造（`self.accounts.identity(p, repos[p].url)`）。
  - `action(path)` 在任何身份/仓库访问之前先 `raise preview_errors[path]`；其余路径仍调用原 `fn(repos[path], children, identities[path])`。
  - `operate_mode` 透传 `repo_states`、`preview_errors`，保持既有位置参数兼容。
- 无效路径与有效路径同为预览事件：进入 `self.events`，`approve` 预览确认框按既有格式列出（异常项「跳过 · 原因」）；确认后执行阶段只接收 `list(plans)`（有效计划项），`preview_events=dict(self.events)` 带入无效项，`finish()` 用 `_build_batch_result(mode, preview_events, self.events)` 一次构建子集结果，并通过 `batch_target.replace_item` 合并回原批次，计数由 `BatchResult` property 自动重算；全部无效/无计划走 `approve` 无计划分支，保留原「没有可…内容」日志与阶段汇总，不弹确认框。
- 取消重试预览：`_finish_preview_only_result` 对 `batch_target` + `cancelled` 在构建批次前提前返回，保持原 `batch_result` 对象、`items`、`counts`、摘要、结果中心不变；不提交、不合并、不推送（预览内部校验/临时索引不写工作区）。
- 批次元数据：沿用 P0① `replace_item` 契约，不改变 `batch_target.operation/mode/status/message/root`，仅替换对应仓库结果并重算展示与计数；原批次「没有可…内容」或取消说明等 `message` 保留（已作为已知语义记录）。`SyncResultCenter.set_batch` 在展示时按 `RESULT_CATEGORIES` 顺序再按 `name`/`path` 排序（不改变 `BatchResult.items` 存储顺序），保证重试替换后树顺序仍符合 P0① 规格。
- 幂等与防重：每次重试都重新 `inspect` + 预览（fetch/snapshot/写树校验），已提交/已是最新仓库在预览阶段转为「无需同步」或由 `publish` 返回无需操作，不产生空提交、重复提交或重复推送；成功/无需同步/跳过/冲突仓库不在重试路径内，其 HEAD/远端保持不变。
- 冲突处理：批次中分类为冲突的项不进入批量重试；单仓入口拒绝冲突项；预览阶段 `inspect` 报未解决合并状态时结果归「冲突（预览阶段）」（`preview_failed=False`、`execution_failed=True`，建议提示人工解决/完成或放弃合并，不会自动重试），重试不会继续合并或清理现场。
- 防重入：重试入口检查 `self.worker`、`self.download_worker` 与 `self.confirming`，任一为真时中文警告返回、不启动第二个 worker、不修改批次；`approve` 的确认框用 `confirming` 锁与 `result_center.set_busy(True/False)` 包裹（finally 复位），防止确认等待期间程序化重入，且不改变现有模态挡板与父窗口可用性；执行阶段仍由 `worker` + `panel` 禁用和 `result_center.set_busy` 禁用重试按钮。

### 4.3 文案与建议关键字补充

- 新增中文原因/建议关键字映射（`_suggestion_for` 的 `RESULT_FAILED` 分支，保持既有 P0① 关键字断言不变）：`已被忽略` → 在「已忽略」恢复并重扫；`不在当前列表` → 重新扫描工作区确认仓库；`不存在`/`不是目录` → 确认仓库路径后重扫；`无法读取仓库状态` → 确认路径、Git 配置与权限后重扫；`合并冲突`/`合并待提交`/`MERGE_HEAD` → 先人工解决冲突并完成或放弃合并，再重新预览，不会自动重试。
- 新增警告/提示文案见 4.1；冲突行 tooltip 与建议明确“重新预览并确认、不会自动重试未解决冲突”。

## 5. 规格预审记录（P0②）

- 预审时间：2026-12-27。预审范围：`AGENTS.md`、`README.md`、`CONTEXT.md`、`docs/开发状态.md`、`retry-failures.md`、`batch-results.md`、`committed-large-files.md`，当前 `app.py`/`relay.py`/`test_app.py` 相关实现与 P0① 测试（工作区基线 `ef8eb17`，干净）。
- 审查来源：环境无 `spawn_teammate`，按规则第 5 节降级派发只读 `subagent`（名称 `spec-reviewer`，独立上下文，仅返回审查意见，未修改任何文件）。
- 审查结论：无硬阻塞。确认按失败集合重试、保留原模式、重读状态与重新预览、经 `batch_target` 合并回写、取消保持原批次、冲突排除与防重入方向正确；提出 3 项需定案决策（第 6 列布局、批次 message/status 保留、item.mode 与 batch.mode 权威）及边界风险（identities/preview_errors 顺序、`self.repos`/`self.rows` 不变量、`invalidate` 后 root 为空、确认框期间重入、预览阶段 MergeConflict 分类、`_finish_preview_only_result` 取消提前返回、结果中心排序、中文建议关键字、树子项 6 列同步、路径规范化、主线程 inspect 开销、冲突框非模态与重复 path）。
- 处理决定（已纳入第 4 节）：
  1. 第 6 列「操作」作为 P0② 对 P0① 五列展示的兼容扩展，前 5 列与详情子项语义不变；占位项/详情子项扩为 6 列。
  2. 保持 P0① `BatchResult.replace_item` 契约，不改变原批次 `status/message/root`；重试仅替换对应项并重算计数/摘要，批次旧 message 保留为已知语义；`set_batch` 展示层按分类/name/path 排序修正规格偏差。
  3. 原模式以 `BatchResult.mode` 为准（批量为合法模式要求），仅 `batch.mode` 非法时单仓回退到 item 合法 mode；避免同一项经不同入口走不同模式。
  4. 预览阶段 `MergeConflict`/`MergePending` 归「冲突（预览阶段）」并给出人工处理建议，不再作为可重试失败；重试预检保留其异常类型并拦截自动继续。
  5. `preview_errors` 在 `action` 身份检查之前抛出，identities 只为有效路径构造；无效路径随 `approve` 预览异常通道进入结果回写；全部无效不弹确认框并保留 P0① 无计划日志文案。
  6. 重试入口拒绝 `self.root` 为空/批次根不一致以及不在 `self.rows` 的仓库，避免破坏主表不变量；`_finish_preview_only_result` 取消分支提前返回。
  7. 增加 `confirming` 锁与 `SyncResultCenter.set_busy`，确认等待期间禁用重试控件并阻止程序化重入；保留原模态确认框行为。
  8. 路径不额外 `resolve()`，沿用扫描得到/结果项保存的原始 Path；重复失败路径在重试入口去重；主线程预检 `inspect` 数量有限，接受（如需可后续移入 worker）。
  9. P0③ 接入后，大文件命中通过 `LargeFilePause` 归类为「跳过 · 预览阶段」，不进入「仅重试失败仓库」；失败仓库重试会再次检查待推送历史，若仍命中则再次暂停，不绕过确认或检查。
- 未决冲突：无。

## 6. 实际验证记录（P0②）

- 实现基线：`origin/main` = `ef8eb17`（0.24.0 开发中，工作区干净；未修改 `README.md`、`docs/开发状态.md`、`docs/开发记录.md`、`version.py`、`CONTEXT.md`、`large_files.py`、`test_large_files.py`、`updater.py`、`build_win.py`、`.github/workflows/release.yml`）。
- 修改文件：`app.py`（结果中心重试控件与 6 列操作列、预览冲突分类、重试入口/状态重读/确认锁/取消提前返回、`operate`/`operate_mode` 可选 `repo_states`/`preview_errors`）、`test_app.py`（新增 5 项重试测试）、`.scratch/reporelay-sync/retry-failures.md`。
- 新增测试要点（`test_app.py`，隔离临时 Git 仓库 + Qt 离屏）：
  1. `test_retry_mixed_batch_only_retries_failed`：一键提交本地快照并同步混合批次（预览失败 + 执行失败 + 成功 + 无需同步 + 冲突），验证「仅重试失败仓库」只处理两项失败仓、确认预览不含其他仓、冲突/成功/无需同步仓 HEAD 与远端不变、冲突现场保留、结果中心计数/摘要/排序/第 6 列控件、无失败时冲突提示与禁用；清空主表勾选后仍可重试。
  2. `test_retry_single_item_preserves_original_mode`：保存快照、预览并推送、一键同步、一键提交本地快照并同步四种模式逐一验证单仓行内「重试」只处理目标仓、另一失败仓对象与 HEAD 不变、确认框标题/按钮/中文预览内容保持原模式语义、`batch.mode` 与 `operation` 保留；快照模式不推送、一键同步不额外提交未保存文件、已提交仓只推已有提交。
  3. `test_retry_cancel_unavailable_and_preview_conflict`：取消批量重试保持原批次对象/items/计数/摘要/结果不变且无提交/推送；仓库已忽略、目录删除、Git 状态损坏分别回写中文原因/建议/详情且仅更新对应项；预览阶段 `MERGE_HEAD` 冲突归「冲突（预览阶段）」并提示人工处理、保留合并现场、无自动重试入口；跳过项不进入失败重试且无行内按钮。
  4. `test_retry_ui_states_and_reentry`：初始/空批次/全成功/冲突无失败时按钮禁用与中文提示；下载 worker 运行中、预览 worker 运行中及确认等待期间直接调用均被拦截且只产生一次确认/执行；确认期间结果中心控件禁用提示正确。
  5. `test_retry_idempotent_when_already_committed_or_pushed`：失败仓随后已手动提交（快照模式）或已手动提交并推送（推送模式）时，单仓重试重新读取状态后转为「无需同步」、不弹确认框、不新增提交/不重复推送，HEAD、提交数与远端均不变，同时覆盖旧 `Repo` 缓存失效（HEAD 变化）场景。
- 既有 P0① 断言未删除、未放宽；现有 44 项 `test_app` 回归全部通过。`large_files` 7 项测试正常纳入全量回归。
- 验证命令与实际结果：
  - `~/.venvs/reporelay/bin/python -m py_compile *.py`：通过。
  - `git -c core.whitespace=cr-at-eol diff --check`：通过。
  - `QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v`：全量 159 项，158 通过、1 项跳过（Windows 原地替换脚本实测），耗时 141.179 秒，OK。
- P0③ 集成回归：全量 164 项，163 项通过、1 项跳过（`test_windows_updater_script_replaces_files_and_cleans_stale_internal`，Windows 原地替换实测），耗时 156.619 秒，OK；完整预览检查、推送前实际 head 复核及与失败重试协同均已通过离屏测试。
- 文档收尾分支复跑：全量 164 项，163 项通过、同一 Windows 专属用例跳过，耗时 153.038 秒，OK。
- 已知限制/待验证：
  - 保持 P0① `replace_item` 契约，重试后原批次 `status/message/root` 不改变（例如由「没有可同步的内容」批次重试成功后摘要仍保留该旧说明）；如需清理旧说明需后续统一调整 P0① 契约。
  - 修复后原为错误状态（如 `NoRemote`）的仓库重试成功后，`self.repos` 使用最新状态且结果正确，但主表行可勾选状态/凭证菜单不额外刷新（需重新扫描或单仓重扫补全）；不影响结果中心与重试流程。
  - Windows 实机、真实双账号跨设备同步仍待现场验证；本轮未打包、未发版、未触发发布工作流。
