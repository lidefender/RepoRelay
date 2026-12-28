# 已提交大文件检查

目标版本 0.24.0。核心模块与同步界面、推送流程接入。

## 接口与边界

- large_files.check_committed_large_files(repo, upstream="") 返回 LargeFileReport。输入为 relay.Repo 和预览已取得的远端提交哈希。使用固定 repo.head，空上游检查全部可达历史，无本地提交返回空报告。
- report.repo_path、items（LargeFile 元组）、has_issues、summary、advice 分别供仓库定位、明细、暂停判断、中文摘要和建议使用。每项包含 repo_path、commit、path、size、size_text、advice。
- 使用 relay.run 只读遍历 upstream..repo.head，原始 NUL 分隔变更配合批量 cat-file 检查普通文件 blob。严格超过 relay.MAX_SIZE（10 MiB）才提示，不按扩展名豁免。按引入或修改的提交和路径报告，后续删除不抵消。合并遍历所有父线，仅对区别于所有父版本的合并结果另报，避免重复提示继承内容。忽略目录、链接、gitlink 和未提交文件。
- 不联网、不取凭证、不更改引用、索引、工作区或历史。仓库、路径、对象异常抛中文 relay.Stop，调用方单仓记录失败。

## 接入约定

预览取得 Plan 后用 plan.repo 和 plan.upstream 检查。结果中心按仓展示摘要、提交、路径、字节数、MiB 和建议，命中仓库单独确认前暂停，其他仓继续。确认绑定预览范围和明细，保留 publish 原有复核；快照或合并产生新提交后，在 push 前用实际新 head 复查，命中以 Stop 中止推送并保留本地提交。保留 reason/snapshot 原自动提交保护，不自动改写历史。

## 验收

test_large_files.py 使用临时本地仓库验证首次及普通推送、阈值两侧、图片与二进制、增改后删除、已推送历史、多仓多文件、合并及中文空格路径、链接与 gitlink、只读性和异常。运行 py_compile、diff --check 和离屏全量 unittest。本轮不升版、不构建、不发版。

## 代码前预审

环境无 spawn_teammate，由只读子智能体 spec-reviewer（spec_reviewer）降级审查本规格、spec.md、sync-ignore.md、项目规则和 relay.py。结论无阻塞冲突。采纳固定哈希、根提交、关闭重命名检测、跳过纯权限变化、覆盖侧线与合并独有及继承上游三种情形；禁止部分克隆隐式取回对象，解码、系统错误与 missing 转为含仓库和原因的 Stop。保留 Plan 比较和原快照约定，实际推送哈希复核留给接入任务。按本次明确分工优先于默认发版规则。验证入口见上节。

## 2026-12-27 离线验证

macOS、Git 2.50.1，项目虚拟环境 py_compile 和 git diff --check（含暂存区）通过。新增 7 项单测独立通过（1.884 秒），离屏全量 unittest 共 141 项，140 通过，跳过 Windows 原地替换脚本实测，耗时 96.644 秒。检查依赖 Git 支持 --no-lazy-fetch，旧版不支持时按仓报错。界面确认、推送复核和 Windows 实机待后续验证。

## 2026-12-27 接入预审与验收约定

环境无 spawn_teammate，降级派 Orca 只读子智能体 spec-reviewer。核对项目规则、README、CONTEXT、状态与最近记录、committed-large-files.md、batch-results.md、retry-failures.md 及相关源码测试，无硬阻塞。按本次任务覆盖旧版历史原样推送、命中可确认放行及仅取消算跳过的描述。保留 0.24.0，不打包、不发版。README 与开发文档由后续任务收尾。

- push、sync、sync_snapshot 共用后台预览。命中返回非异常暂停对象，归预览阶段跳过，不计两阶段失败，不参与确认执行及失败重试。检查异常归预览失败，冲突沿用原分类。重试重新检查，取消重试保留原批次。snapshot 不查历史。
- 采纳审查意见，主表、排序、确认、无计划判断区分暂停和 Plan，修复外部结果提前返回遗漏详情。混合批次只确认可执行仓，全暂停只记日志与结果中心。逐项保留提交、路径、MiB 与字节，给出仓库和建议。
- publish 在实际 push 前按最终哈希和原 upstream 复查，含共用出口的建仓发布。命中归执行失败，保留快照或合并，不改写历史。纯快进无需推送。
- 验收采用临时本地裸仓及 Qt 离屏，覆盖首次与增量、删除与多项、阈值、混合冲突及异常、取消、重试、纯快照、实际新提交复核，运行 py_compile、diff --check 和全量 unittest。

## 2026-12-27 接入实现（P0③）

- 预览数据流：`app.operate()` 在 `push`、`sync`、`sync_snapshot` 预览 action 取得 `Plan` 后，以 `plan.repo` 与 `plan.upstream` 调用 `large_files.check_committed_large_files`；命中返回非异常 `LargeFilePause` 对象写入预览事件，不进入 `approve()` 的可执行 `plans`。`snapshot`（快照预览/保存快照）走 `local_only`，不检查已提交历史，保留 `relay.snapshot` 的未提交大文件、密钥、忽略、图片过滤与已暂存排除项保护。
- 状态/分类映射：`LargeFilePause` 通过 `_external_fields` 映射为分类「跳过」、阶段「预览阶段」、`preview_failed=False`、`execution_failed=False`，不计入失败/成功/无需同步；检查抛 `Stop` 仍按预览阶段失败并按仓隔离。结果中心五类计数与总数准确，暂停项第 6 列无重试入口；日志汇总未完成数含暂停仓并单列「大文件暂停 N 个」。
- 确认框：`approve()` 将暂停仓完整列入预览文本（仓库名/路径、完整提交哈希、文件路径、MiB 与字节数、中文原因与 `report.advice` 建议），提示说明超过 10 MiB 暂停该仓、其他仓库继续、不自动改写历史；确认标题/按钮只统计未暂停仓，全部暂停不弹确认框而直接形成结果。取消不提交、不合并、不推送，`batch_target` 取消保留原批次。
- 结果中心详情：暂停详情逐条保留每个大文件条目（完整 commit、path、`size_text`）并附建议；同仓多提交/多文件逐项列出，不合并成一条。`relay.large_file_details` 统一生成预览暂停与推送前复核的明细。
- 执行阶段复核：`relay.publish()` 在快照提交与远端合并得到实际 `head` 后、执行 `git push` 前，以 `replace(repo, head=head)` 与 `plan.upstream` 再次调用大文件检查；命中时抛出含仓库、提交、路径、大小与建议的中文 `Stop`，不 push、保留本地提交、不改写历史；`plan.upstream..head` 范围避免误报已推送提交，纯快进/无需推送不触发。`projects.send` 共用 `publish`，建仓发布同样受保护；原有 fetch 复核、快照/合并语义与未提交过滤逻辑未改动。
- 重试协同：暂停仓归「跳过」而非「失败」，不进入 `retry_failed_batches()`/`retry_failed_item()`；其他失败仓重试重新走完整预览，仍会再次执行大文件检查并在命中时暂停，取消重试保持原批次不变；未解决冲突仍按冲突处理。

## 2026-12-27 接入测试与验证（P0③）

- 新增/调整测试：
  1. `test_app.Desktop.test_large_history_pause_and_cancel`：首次推送历史含两个 >10 MiB 文件（之后删除使 HEAD 树干净，含中文与空格路径），预览暂停；确认框与结果中心详情含仓库、两个提交、路径、字节数、建议；同批正常仓可推送成功，暂停仓远端未创建、本地 HEAD 不变；覆盖取消与确认两次流程。
  2. `test_app.Desktop.test_large_increment_modes_and_snapshot`：更早已推送的大文件不阻断；恰好 10 MiB 不暂停、10 MiB + 1 字节暂停；`push`/`sync`/`sync_snapshot` 均暂停；保存快照不调用已提交历史检查，未提交大文件仍不提交、不推送。
  3. `test_app.Desktop.test_large_check_failure_retry_pauses`：检查异常按预览阶段失败记录；重试重新预览命中后转为跳过，无确认框、重试按钮禁用、远端未推送。
  4. `test_app.Desktop.test_large_recheck_after_snapshot`：模拟快照产生新 head 后推送前复核命中，结果按执行阶段失败展示，保留本地提交、不推送，详情含新提交、路径、大小与建议。
  5. `test_relay.Local.test_large_merge_result_stops_push`：同步合并后的合并结果超过 10 MiB 时 `publish` 复核抛 `Stop`，保留合并提交与两个父节点，远端不变。
  6. `test_retry_mixed_batch_only_retries_failed`：混合批次加入大文件暂停仓，验证冲突、预览失败、执行失败、成功、无需同步、暂停六类计数与摘要；暂停仓不进入「仅重试失败仓库」，重试只回写失败仓且其他仓状态不变。
- 验证命令与实际结果（macOS，Git 2.50.1）：
  - `~/.venvs/reporelay/bin/python -m py_compile *.py`：通过。
  - `git -c core.whitespace=cr-at-eol diff --check`：通过。
  - `QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v`：全量 164 项，163 通过、1 项跳过（`test_windows_updater_script_replaces_files_and_cleans_stale_internal`，Windows 原地替换脚本实测），耗时 156.619 秒，OK。
- 预审来源与续做核对：前序已在规格保留只读 spec-reviewer 预审结论（环境无 spawn_teammate，降级只读子智能体）并逐条落实到实现；本次续做逐项核对预览暂停、分类映射、确认框、结果中心详情、执行复核与重试协同，与既有预审结论一致，无新增阻塞。补充只读复核子智能体未在时限内返回，已停止，不改变既有预审结论。
- 后续文档收尾已处理（2026-12-28）：README 已说明待推送历史中的大文件会暂停该仓并提供提交、路径、大小与建议；`retry-failures.md` 保留 P0③ 接入后的重试协同说明；`batch-results.md` 分类映射表已列出「已提交大文件命中」（跳过/预览阶段）。此注记用于记录原待办的处理结果，不改变本规格主体与验收历史。
