# RepoRelay 0.26.0 · 定时自动同步（核心引擎、持久化、策略与主窗口集成）

状态：阶段 1 核心引擎/持久化/策略与隔离测试、阶段 2 `app.py` 主窗口接入与集成测试均已实现并集成；目标版本 `0.26.0`，版本与文档收口完成；独立复验已完成（报告基线与结论以 `docs/开发状态.md` 与 `docs/开发记录.md` 为准）。真实 GitHub 网络（SSH/gh 授权、私有远端）、Windows 实机与大型仓库、真实睡眠/唤醒与跨设备表现仍待现场验证。（阶段 1 当时未修改 `version.py`、`README.md`、`docs/`、`CONTEXT.md`、`app.py`、`relay.py`、`large_files.py`、`accounts.py`、`test_app.py`、`test_relay.py`；版本与文档收口已由后续阶段与文档 worker 完成，历史范围与验收记录见下。）

## 1. 范围与硬约束

- 本阶段新增：`scheduled_sync.py`（计划模型、原子持久化、可控时钟调度、单飞/租约守卫、默认/自动快照执行策略、逐仓结果与批次摘要）、`test_scheduled_sync.py`、本规格。
- 复用（只读）：`relay.inspect`、`relay.fetch`、`relay.integrate`、`relay.snapshot`/`preview_snapshot`/`save_snapshot`/`publish` 的既有规则、`large_files.check_committed_large_files`、`relay.run`、`relay.Stop`/`MergeConflict`/`MergePending`/`NoRemote`/`Identity`/`Repo`/`MAX_SIZE`。
- 硬约束：所有测试仅使用隔离临时 Git 仓库、本地裸远端、可控时钟与 Qt 离屏（如需）；不访问真实网络/用户仓库，不读取或写入用户真实计划，不操作用户真实环境；不改现有规则文件；不打 tag、不创建/更新 Release、不触发 `Windows Release` 工作流。PR 只跟进到可合并，不批准、不合入 main。
- 本阶段不做 Git 提交以外的外部发布动作；所有时间逻辑通过可注入时钟/显式 `now` 传入，核心逻辑不直接调用 `time.time()`。

## 2. 计划模型与持久化

### 2.1 `ScheduledPlan` 字段（默认关闭）

| 字段 | 类型/默认 | 说明 |
| --- | --- | --- |
| `plan_id` | `str`，必填 | 计划/工作区稳定标识（可由 `new_plan()` 生成） |
| `root` | `str`，必填 | 工作区根目录 |
| `repos` | `tuple[str, ...]` | 选定仓库相对键（相对 `root` 的 POSIX 路径；根仓库为 `"."`） |
| `branch` | `str`，必填 | 计划分支 |
| `remote` | `str`，默认 `"origin"` | 计划远端名 |
| `target_branch` | `str`，默认空 | 计划上游目标分支；空时等同 `branch` |
| `schedule_kind` | `"interval"`/`"daily"`，默认 `"interval"` | 调度方式 |
| `interval_minutes` | `int`，默认 `60`（>=1） | 间隔分钟数 |
| `daily_time` | `"HH:MM"`，默认 `"09:00"` | 每日本地时间 |
| `auto_snapshot` | `bool`，默认 `False` | 显式启用自动快照再同步；启用前需中文风险提示确认 |
| `enabled` | `bool`，默认 `False` | 是否启用计划 |
| `paused` | `bool`，默认 `False` | 暂停状态（暂停期间不执行） |
| `anchor_at` | `float \| None` | 启用/恢复时刻（间隔模式锚点） |
| `next_run_at` | `float \| None` | 下次执行时间（epoch 秒） |
| `last_run_at` | `float \| None` | 上次实际执行时间（epoch 秒） |
| `last_trigger` | `str` | 上次触发方式：`scheduled`/`manual` |
| `last_summary` | `str` | 上次批次摘要 |
| `last_results` | `tuple[dict, ...]` | 上次逐仓结果摘要（仓库键/名称/分类/动作/原因/提交/建议） |
| `last_skip_reason` | `str` | 最近一次定时跳过原因（手动忙/重启错过槽位等） |
| `last_skip_at` | `float \| None` | 最近一次定时跳过时间 |
| `last_slot` | `str` | 已消费槽位标识（防重复执行） |
| `generation` | `int`，默认 0 | 执行代次（每次执行递增） |
| `running_lease` | `str`，默认空 | 已预留未完成执行的租约令牌（崩溃恢复标记） |
| `running_trigger` | `str`，默认空 | 预留中的触发方式 |
| `running_started_at` | `float \| None` | 预留/开始执行时间 |
| `extra` | `dict` | 未知顶层字段原样保留（含嵌套未知非敏感字段） |

- 校验：必填项/严格类型（`bool` 不是合法整数；时间戳拒绝 `NaN`/`inf`）/分支名与远端名安全字符（禁止前导 `-`/`.`、`..`、控制字符与换行，避免 Git 选项注入）/相对仓库键（非空、去重、禁止绝对路径、`..`、空段、反斜杠、控制字符，大小写折叠冲突拒绝）/`root` 为绝对且规范化路径、非符号链接根/`plan_id` 安全字符且唯一/调度值（间隔 `interval_minutes` 为正整数，每日 `HH:MM` 为 `00:00`–`23:59`）；错误全部为中文 `ScheduleError`（继承 `relay.Stop`）。
- 敏感字段保护：持久化与加载递归检查计划配置与 `extra` 的键名，拒绝凭据类键（`token`、`password`、`passwd`、`secret`、`passphrase`、`private_key`、`credential` 等完整词/词段匹配，不误伤 `tokenizer` 等普通词）；错误不输出字段值；计划模型本身不含凭据、SSH 私钥路径/内容、密码或 token，`last_results` 只保存精简结构字段且诊断文本经脱敏（token/URL 凭据/`identity.protected` 私钥路径）。
- 默认值：`enabled=False`、`auto_snapshot=False`、`paused=False`。
- 固定文案常量：
  - `RUN_WHILE_OPEN_NOTICE = "定时自动同步仅在 RepoRelay 应用运行期间生效，退出应用后停止；重新启动后按已保存的计划恢复计时。"`
  - `AUTO_SNAPSHOT_RISK_NOTICE`：说明自动快照会提交符合规则的工作区改动到当前分支后尝试推送、排除项规则以及需要人工核对的风险。
  - `Engine.set_auto_snapshot(plan_id, True, acknowledged=False)` 未确认风险时拒绝并返回中文提示；`plan.risk_notice()` 在自动快照开启时返回风险文案。
- 持久化：`serialize_plans`/`deserialize_plans` 处理 JSON dict（`{"version": 1, "plans": [...]}`），保留未知文档顶层字段与计划 `extra`；`PlanFileStore` 原子写（同目录临时文件 + `fsync` + `os.replace`，POSIX 权限 `0o600`，拒绝符号链接计划文件），加载不存在文件返回空计划；`MemoryPlanStore` 可注入测试。损坏 JSON、根类型错误、版本不支持/缺失、单计划校验失败分别返回中文原因；文件级损坏/版本不支持/符号链接记录为加载错误并**阻止后续保存**（`save` 抛中文 `ScheduleError`，需显式 `overwrite_load_errors=True` 才允许覆盖），避免下次保存覆盖原文件；单计划校验错误同样记录并阻止静默覆盖；加载失败不崩溃。**`PlanFileStore` 构造不读写默认路径；`default_plan_path()` 仅在阶段 2 集成显式调用时使用（阶段 2 已实现，见 §10）。**

## 3. 调度计算与守卫

### 3.1 本地时间与下次执行时间

- `clock` 可注入（`now() -> float`；也接受显式 `now` 参数）；默认 `SystemClock`。**本地时间换算独立注入 `LocalTime` 适配器**（默认系统本地时区，测试可注入 `zoneinfo` 时区或假适配器）：`to_local_timestamp` 以本地日历时间 `HH:MM` 计算候选。
- 间隔模式：启用/恢复时 `anchor_at=now`，周期网格为 `anchor_at + k*interval`（k>=1）；下一次始终取网格上**严格大于当前参考时刻**的最小时间（启用/恢复参考 `now`；执行结束参考结束时刻；忙跳过参考当前时刻）。`last_run_at` 记录执行完成时刻；该网格避免执行耗时导致周期漂移。间隔必须为正整数分钟。
- 每日模式：使用本机本地时区/注入 `LocalTime`，对每个本地日历日分别以 `fold=0` 与 `fold=1` 取候选时间戳，选出**严格大于当前时刻的最早** `HH:MM`；秋季回拨时第二个 `01:15` 之后仍能取到第二次 `01:30`，若两次都已过去则顺延次日；春季不存在的时刻按平台/时区规范化后仍校验严格大于当前时刻；跨午夜、周末、闰年（含 2 月 29 日）顺延自然日。
- 状态机与幂等：
  - 默认关闭，未启用不执行；不变量：`enabled=False` 或 `paused=True` 时 `next_run_at=None`；`paused=True` 仅在 `enabled=True` 时合法；
  - `enable`：已启用时幂等（不改已排时间/暂停状态）；未启用时置 `enabled=True`、`paused=False`、`anchor_at=now`、`next_run_at=下一个严格未来时间`；`auto_snapshot=True` 时未传 `acknowledge_auto_snapshot=True` 拒绝并返回中文风险提示；
  - `disable`：置 `enabled=False`、`paused=False`、`next_run_at=None`、`anchor_at=None`，保留历史运行记录；
  - `pause`：仅在已启用时允许（否则中文错误）；已暂停幂等；置 `paused=True`、`next_run_at=None`；
  - `resume`：仅在已启用时允许（否则中文错误）；未暂停幂等；置 `paused=False`、`anchor_at=now`、`next_run_at` 重新取严格未来时间，**不补跑暂停期错过的槽位**。
- 立即试跑（`run_now`）：阻塞式同步 API；计划不存在抛中文 `ScheduleError`；暂停/已停止/忙（执行租约占用或 `manual_busy`）/作用域不可用返回 `RunOutcome(started=False, reason=中文原因)` 不抛异常；未启用计划允许试跑但不改变 `enabled`、不设置定时 `next_run_at`；已启用且未暂停计划在**抢占租约时**先把 `next_run_at` 推进到严格未来；记录 `last_run_at`/`last_trigger=manual`/`last_summary`/`last_results`，完成后清空跳过原因。
- 睡眠/唤醒、持久化顺序与防重入：
  - 同一计划同一时间最多一次执行；槽位标识 `slot_id = f"{plan_id}@{int(due_at)}"`（手动为 `manual@{generation}@{int(now)}`）；重复 tick/唤醒命中 `last_slot` 直接忽略并推进；
  - **副作用前预留**：tick/run_now 抢占租约时先递增 `generation`、写入 `last_slot`、`running_lease`/`running_trigger`/`running_started_at`、推进已启用计划的 `next_run_at` 到严格未来并**原子持久化**；预留保存失败则恢复内存状态、不执行任何 Git 写操作并返回中文错误；执行完成（含异常）后仅在此代次/租约匹配时清理运行中字段、写入 `last_run_at`/`last_trigger`/`last_summary`/`last_results`，并依据**最新计划状态**重算/清空 `next_run_at`（若执行期间被暂停/禁用，不重新排期、不覆盖用户新状态）；
  - 崩溃恢复：启动/`start()` 发现 `running_lease` 非空视为已消费但未完成的槽位，不自动重跑，清理运行中字段、把 `next_run_at` 排到未来并记录中文 `last_skip_reason`；
  - 运行中休眠后跨多个间隔/多日唤醒，调度到期时最多补跑一次；执行结束后 `next_run_at` 严格推进到未来，不连续补跑 N 次；
  - 应用关闭期间错过的槽位：引擎构造/`start()` 把已启用未暂停计划的过去 `next_run_at` 重排到下一个未来时间并记录中文 `last_skip_reason`，不自动补跑（除非用户点立即试跑）；
  - 时钟回拨/跳变：已推进的 `next_run_at` 严格大于当前时间，槽位/代次/租约/持久化预留共同防止双跑。
- 单飞/租约与互斥：
  - 引擎内共享执行租约（同一时刻最多一个计划/试跑在执行）；状态锁只在短临界区持有，执行/执行器调用期间不持锁，允许并发 `tick`/`run_now` 立即返回跳过；
  - 同一计划正在执行时后续 tick 跳过不排队；其他计划到期遇到全局忙也跳过并消费该槽位（更新 `last_slot`/`next_run_at`/跳过原因），不排队（§12 修订补充：同一轮 `tick` 多个计划同时到期时仅首个取得租约执行，其余同 tick 到期槽位在预留租约后立即按忙跳过消费且不排队；见 §12.5）；
  - 注入的 `manual_busy` 接口（可调用返回 bool/原因字符串，或对象含 `is_busy()`）表示应用层手动任务占用：定时 tick 到期时跳过并记录中文原因且推进 `next_run_at`（不排队、不并发写仓库）；`run_now` 同样拒绝；provider 异常按占用保守处理；
  - 租约含 `lease_id`（随机令牌）/`plan_id`/`generation`/`slot_id`/`trigger`/`started_at`；执行结束（包括异常）只释放匹配租约；提供 `engine.status()`、`engine.is_busy()`、`engine.active_lease()` 供 app.py 共享锁；
  - 执行异常被捕获为失败结果/批次并持久化（结果保存失败不丢内存状态，记录 `persist_error`），不释放失败槽位重跑，不影响后续计划；
  - `stop()`/`shutdown()` 停止新的抢占；执行中的任务自然完成并回写；停止后 `tick`/`run_now` 返回中文跳过原因。

## 4. 执行策略（实时复核、保守跳过、永不强推）

### 4.1 通用与作用域

- 每个选定仓库按**相对键深度降序、同级按键稳定排序**（子仓先于父仓）依次处理：相对键解析与越界/链接检查 → 忽略集判断 → 就绪作用域校验（`scope.workspace_repos` 非 `None` 时选定仓库键必须属于已扫描就绪集合，否则跳过且不产生 Git 副作用；§12 补充） → `relay.inspect` 实时检查（禁用扫描缓存）→ 计划分支/远端/目标分支一致性 → `identity.check()` → `relay.fetch(..., allow_new=True)` → 计算 ahead/behind → 读取实时严格工作区状态 → 按模式处理。每个仓产生独立结果，异常隔离、其他仓继续。
- **作用域（按计划 `root`）**：`scope_for(root)` 返回 `WorkspaceScope(root, children, ignored, workspace_repos)` 或 `None`/抛异常；为 `None` 或抛异常时拒绝执行该计划，不产生 Git 写操作，记录中文原因（“工作区尚未扫描或根目录已切换，未执行定时同步；请先扫描该工作区”），并消费槽位/记录跳过原因。`children`（扫描边界+关联工作树）必须属于该计划根目录；`ignored` 接受相对键或绝对路径并规范化为相对键/绝对路径比较；`workspace_repos` 仅提供该根目录内现有未忽略的相对键；外部/同级仓库不在相对键模型内，阶段 2 不纳入计划。缺失/越界/链接仓库键 → 跳过中文原因；选定但已忽略 → 跳过中文原因；未选定仓库只进 `batch.unselected`（排除已忽略），不进入成功计数。
- 网络/认证错误、超时、仓库异常按仓记录中文原因与建议并继续其他仓库；Git 子进程沿用 `relay.run` 的无交互环境（`GIT_TERMINAL_PROMPT=0`、无 stdin 输入）；核心为阻塞式后台 API，不 sleep、不等待交互、不索取 token。**永不 `--force`/强推、永不自动解决冲突、永不自动 merge 分叉、永不改写历史**。
- 默认模式“干净”采用严格定义：`git status --porcelain=v1 -z --no-renames --ignore-submodules=none` 无任何输出（含未跟踪非忽略文件/产物目录、已暂存、未暂存、未合并）。该定义比手动一键同步更严格，会在风险/说明文案中注明“有未提交改动或未忽略产物时不会自动推送”。
- 自动快照 `auto_snapshot=True` 仅显式开启（默认关闭，启用前需中文风险提示确认）；遇到脏仓库且远端领先/分叉一律跳过（不自动合并，与手动“一键提交本地快照并同步”不同），风险文案中明确。
- 未出生分支：默认模式不自动初始化（远端已有提交→跳过；空仓→无需同步）；自动快照模式在远端分支不存在/为空时允许创建初始快照并首次推送，同样受大文件/规则保护。

### 4.2 异常/阻止条件到五类结果的固定映射

| 条件/异常关键字 | 分类 | 动作 | 建议要点 |
| --- | --- | --- | --- |
| `MergeConflict`（未合并项） | 冲突 | 跳过 | 人工解决并完成或放弃合并，不会自动重试 |
| `MergePending`（`MERGE_HEAD` 无未合并项） | 跳过 | 跳过 | 核对后 `git merge --continue` |
| `inspect` 的 `Stop`：`游离 HEAD`、`请配置上游`、`多地址`、`镜像`、`子模块`、`关联工作树`、`仓库根目录变更`、`Git 操作未结束` | 跳过 | 跳过 | 按原因手动修正后重试 |
| `NoRemote` / 目标分支/远端/目标分支与计划不一致（目标变化） | 跳过 | 跳过 | 重新扫描并更新计划目标或手动配置上游 |
| 分叉（ahead>0 且 behind>0）、无共同历史、未出生分支且远端已有提交 | 跳过 | 跳过 | 手动合并/整合，不自动合并或强推 |
| 默认模式工作区不干净 | 跳过 | 跳过 | 提交或改用自动快照模式 |
| 自动快照阻止：`部分暂存`、`已暂存的排除项`、`新顶层目录有暂存改动`、`父仓库与子仓库重叠`、`关联工作树重叠`、`工作区/暂存区已变化`、`快照包含计划外的文件`、`预览后文件或暂存区变化`、`提交前仓库或暂存区变化` | 跳过 | 跳过 | 整理暂存区/重新扫描/处理边界后再试 |
| 自动快照时远端领先、分叉、无共同历史、冲突 | 跳过 | 跳过 | 先手动整合远端或关闭自动快照 |
| 已提交大文件命中（`report.has_issues`，含首次推送、增后删、快照后复核） | 跳过 | 跳过 / 仅快照（未推送） | 给出仓库/提交/路径/大小与 `report.advice`；保留本地提交、不改写历史 |
| 快照后/推送前远端变化、目标变化 | 跳过 | 仅快照（未推送） | 保留本地快照，手动整合远端后重试 |
| `Identity.check` 失败、凭证缺失、认证/授权失败、需要交互授权、网络错误/远端不可达/超时 | 失败 | 失败 | 检查凭证/账号/网络与远端地址；不会弹交互授权 |
| 推送被拒（非快进/分支保护等）或远端提交核对不一致 | 失败 | 失败 | 保留本地提交，人工核对远端后重试 |
| `large_files.check_committed_large_files` 异常、Git 对象/解析/快照提交后钩子异常（已产生提交时注明保留哈希） | 失败 | 失败 / 仅快照（未推送） | 保留诊断与本地提交 |
| 其他意外异常 | 失败 | 失败 | 记录中文原因与诊断 |
| 无共同历史/空仓等无需处理 | 无需同步 / 跳过 | 无操作 / 跳过 | 按具体原因 |

- 认证关键字包含 `permission denied`、`authentication failed`、`could not read username`、`could not read password`、`publickey`、`access denied`、`terminal prompts disabled`、`not authorized`、`unauthenticated`、`401`、`403`、`私钥不可用`、`未配置`、`请为仓库指定凭证`、`gh 登录凭证仅适用于`、`请选择存在的 ssh 私钥` 等；网络关键字包含 `could not resolve hostname`、`connection timed out`、`failed to connect`、`network is unreachable`、`connection refused`、`timed out`、`Could not read from remote repository`、`ssh: connect` 等；推送拒推关键字包含 `rejected`、`non-fast-forward`、`fetch first`、`failed to push some refs`、`updates were rejected`、`remote contains work`、`stale info` 等。
- 建议/原因均为中文，原因首行简洁、详情保留完整诊断（token/URL 凭据/私钥路径脱敏，见 §2）。

### 4.3 默认模式（`auto_snapshot=False`，只同步已提交内容）

1. 预检：`relay.inspect` → 目标一致 → `identity.check()` → `relay.fetch(repo, identity, allow_new=True)` → `rev-list --left-right --count head...upstream` 计算 ahead/behind（无本地提交/远端为空分别处理）→ 严格工作区状态；脏仓库一律跳过（不发任何写操作）。
2. 本地领先（`ahead>0, behind==0`）：
   - 调用 `relay.preview(repo, children, identity, sync=False, take_snapshot=False)` 实时复核（其自身再次 `inspect`/`fetch`/计算；若远端已变化抛 `远端有未整合的提交` 或 `仓库已变化` → 按跳过处理）；取得 `plan`，调用 `large_files.check_committed_large_files(plan.repo, plan.upstream)`（含首次推送 `upstream=""`、中途添加后删除）；命中 → 跳过并中文给出仓库/提交/路径/大小/建议；检查异常 → 失败；
   - 通过后调用 `large_files`/`relay.publish(plan, children, identity, message, sync=False, take_snapshot=False)`：`publish` 内部再次 `fetch` 核对远端未变化（变化抛 `远端已更新，请重新预览` → 按跳过处理，远端不变）、再次检查 `inspect`/`write-tree`、对实际 head 再做大文件复核、执行 `push --no-follow-tags --recurse-submodules=no`（无 force）、`ls-remote` 核对远端并再次 `inspect`；成功 →「成功」动作「推送」，`remote_verified=True`。
3. 远端领先（`behind>0, ahead==0`）：
   - 使用自实现的安全快进 `_fast_forward_only(repo, upstream, children)`：在执行前重新 `inspect`/`check_children`/复核 `rev-list --left-right --count` 必须为 `ahead==0, behind>0`（否则跳过，绝不交给会合并的 `relay.integrate`）、检查远端新增路径与本地文件/关联工作树重叠（等价 `relay.integrate` 的安全保护）、复核工作区干净、`inspect` 不变，执行 `git -c rerere.enabled=false -c branch.<branch>.mergeOptions= merge --ff-only --no-edit --commit --no-autostash --no-overwrite-ignore --no-rerere-autoupdate <upstream>`；核对 `HEAD==upstream` 并 `ls-remote` 核对远端分支仍为 upstream；成功 →「成功」动作「快进」，`remote_verified=True`；任何失败/冲突 → 按 §4.2 分类并保留现场。
4. 两端一致（`0/0`）：「无需同步」动作「无操作」；空仓库（本地与远端均无提交）同样「无需同步」。
5. 分叉（`ahead>0 and behind>0`）、无共同历史、未出生分支远端已有提交、目标变化 → 跳过，无合并、无推送、无强推、远端与本地引用不变。

### 4.4 自动快照再同步模式（`auto_snapshot=True`）

1. 干净的仓库按 §4.3 默认规则处理。
2. 脏仓库先看 fetch 后的远端：
   - `behind>0`（含分叉）、无共同历史、冲突/待提交合并 → 跳过，**不产生快照、合并或快照分叉**；
   - 目标/远端不一致 → 跳过；
   - 调用 `relay.preview_snapshot(repo, children, identity)` 复用既有快照规则（Git 忽略、构建产物、密钥、>10 MiB、图片规则、链接、二进制、部分暂存/已暂存排除项、父子边界/关联工作树等）；阻止条件按 §4.2 → 跳过并给中文原因与建议；`Plan.upstream` 为空且 `ahead=0`，后续必须使用本轮实际 fetch 到的 `upstream`；
   - 无合规改动（`plan.changes` 为空）：不产生空提交；若已有待推提交且 `behind==0`，按 §4.3 第 2 步推送既有提交（`changed_count=0, excluded_count=len(skipped)`）；否则「无需同步」并注明排除项数量；
   - 有合规改动：
     - 调用 `relay.save_snapshot(plan, children, identity, message)` 提交到当前分支（仅本地；提交说明固定中文如 `RepoRelay 定时自动同步 YYYY-MM-DD HH:MM:SS`，不含路径/凭据；仅提交合规变更，不含排除项；绝不强推/改写历史）；提交后重新 `relay.inspect` 取实际新 head 并核对分支/远端/目标未变；
     - 用新 head 的 `Repo` 与 `upstream` 调 `large_files.check_committed_large_files` 复核；命中 → 不推送、保留本地快照、跳过并给完整明细/建议（`action=仅快照（未推送）`、`snapshot_commit=new_head`、`commit=new_head`）；检查异常 → 失败并注明保留哈希；
     - 推送前重新 `fetch` 核对远端：若返回值不等于本轮 `upstream`（含远端前进、分叉、分支被删为空）→ 不推送、保留本地快照、跳过并说明（原/现远端哈希）；随后再 `inspect` 核对目标分支/远端未变；
     - 保持远端未变时调用 `relay.preview(new_repo, children, identity, sync=False, take_snapshot=False)` 与 `relay.publish(plan_after, children, identity, message, sync=False, take_snapshot=False)`：`publish` 再次 fetch 核对、复核 write-tree/大文件、普通推送并 `ls-remote` 核对、再次 inspect；成功 →「成功」动作「快照并推送」，`snapshot_commit=commit=new_head`，`remote_verified=True`，详情包含变更数、排除数、快照哈希、推送/核对哈希；若 publish 因推送前复核发现大文件/远端已更新失败，按 §4.2 归为跳过/失败并保留本地快照；
     - `save_snapshot`/`publish` 的 `Stop` 按 §4.2 的关键字映射分类；若提交已产生（如钩子复核异常）保留本地提交并报告哈希，不推送。

## 5. 逐仓结果、批次摘要与核心 API

### 5.1 结果语义

- 分类与现有五类一致：`成功`/`无需同步`/`跳过`/`冲突`/`失败`。动作：`推送`/`快进`/`快照并推送`/`仅快照（未推送）`/`无操作`/`跳过`/`失败`（冲突项动作记 `跳过`，分类仍为冲突）。阶段：`执行阶段`。
- `ScheduledRepoResult` 字段：`repo_key`、`path`（`Path`）、`name`、`mode`（`sync`/`sync_snapshot`）、`operation`（`一键同步`/`一键提交本地快照并同步`，与 `MODE_OPERATIONS` 一致）、`branch`、`remote`、`target`、`category`、`action`、`stage`、`reason`、`suggestion`、`detail`、`commit`、`upstream`、`snapshot_commit`、`remote_verified`、`ahead`、`behind`、`changed_count`、`excluded_count`、`started_at`、`finished_at`；只读属性 `preview_failed=False`、`execution_failed`（`category in (冲突, 失败)`）、`preview_result=""`、`execution_result`（如 `分类 · 动作 · 原因首行`）、`to_app_dict()`。
- `commit` 语义：推送/快照并推送为新的 head；快进为远端 head；仅快照（未推送）为本地快照 head；跳过/失败/无需同步为当前已知本地 head（未知为空串）。`upstream` 为本轮 fetch 得到的远端哈希（未知为空串）。`remote_verified=True` 仅当远端分支经 fetch/ls-remote 与该结果对应哈希核对一致（成功推送/快进/无需同步）；其余为 False。`changed_count`/`excluded_count` 在默认模式为 0/0，在自动快照模式为实际合规/排除项数量（无合规改动时 0/排除数）。
- `ScheduledBatchResult` 字段：`plan_id`、`mode`（默认 `sync`，自动快照 `sync_snapshot`）、`operation`、`trigger`（`scheduled`/`manual`）与 `trigger_label`（`定时`/`立即试跑`）、`root`（`Path`）、`started_at`、`finished_at`（epoch 浮点秒）、`items`、`unselected`、`message`、`slot_id`、`generation`、`lease_id`；属性 `total`、`counts`（五类字典）、`success_count`（`成功`）、`noop_count`、`skipped_count`、`conflict_count`、`failed_count`（仅 `失败`）、`problem_count`（跳过+冲突+失败）、`unselected_count`、`all_success`（`total>0` 且无 `unselected` 且所有项为成功/无需同步才为真）、`summary_text()`、`to_app_dict()`。
- 摘要中文给出模式/触发方式、五类计数、总数、未选定数（若有）；部分失败/跳过/冲突绝不显示为全部成功。批次 `message` 可含触发与时间说明。
- 供 app.py 映射：`to_app_dict()` 输出 `mode`、`operation`、`trigger`、`trigger_label`、`started_at`、`finished_at`、`root`（`Path`）、`summary`、`counts`、`total`、`unselected`、`items`；每个 item 的 dict 含 `path`（`Path`）、`name`、`mode`、`operation`、`stage`、`category`、`reason`、`suggestion`、`detail`、`preview_result`、`execution_result`、`preview_failed`、`execution_failed`、`commit`。`ScheduledRepoResult` 同时提供同名只读属性，可被 app `_external_fields` 识别；`mode` 直接对应 `MODE_OPERATIONS` 的 `sync`/`sync_snapshot`，失败项可经现有 `retry_failed_batches()`/`retry_failed_item()` 以原模式重新预览确认；跳过/冲突项不可自动重试。

### 5.2 核心 API（阶段 2 已按此接线，见 §10）

- 常量：`RESULT_*`/`RESULT_CATEGORIES`、`ACTION_*`、`STAGE_EXECUTE`、`MODE_SYNC`/`MODE_SYNC_SNAPSHOT`、`TRIGGER_SCHEDULED`/`TRIGGER_MANUAL`、`APP_OPERATIONS`（映射 `sync`/`sync_snapshot` 到中文操作名）、`RUN_WHILE_OPEN_NOTICE`、`AUTO_SNAPSHOT_RISK_NOTICE`、`PLAN_STORE_VERSION`、`DEFAULT_SNAPSHOT_MESSAGE_PREFIX`。
- 模型与持久化：`ScheduleError(Stop)`、`ScheduledPlan`、`new_plan(root, repos, branch, remote="origin", **options)`、`validate_plan(plan)`、`plan_to_dict`/`plan_from_dict`、`serialize_plans(plans, document_extra=None)`、`deserialize_plans(data)`、`PlanLoadResult(plans, errors, document_extra)`、`PlanFileStore(path)`（`load()`/`save(plans, overwrite_load_errors=False)`/`clear_load_errors()`/`load_errors`）、`MemoryPlanStore(initial=None)`、`default_plan_path()`。
- 时间：`SystemClock`（`now()`）、`LocalTime(tz=None)`（`to_local_datetime(ts)`、`next_daily_timestamp(now, hhmm)`）；`next_interval_time(now, anchor, interval_seconds)`、`next_daily_time(now, hhmm, local_time=None)`、`compute_next_run(plan, now, local_time=None)`。
- 作用域与执行：`WorkspaceScope(root, children=(), ignored=frozenset(), workspace_repos=None)`、`RunContext(plan_id, trigger, due_at, slot_id, generation, lease_id, now=0.0)`、`execute_plan(plan, *, trigger, now=None, clock=None, local_time=None, identity_for=None, scope=None, context=None, message_prefix=...) -> ScheduledBatchResult`。
- 引擎：`ScheduledSyncEngine(store, *, clock=None, local_time=None, identity_for=None, scope_for=None, manual_busy=None, runner=None)`：
  - 构造时加载 `store` 并调用启动恢复（处理错过槽位/崩溃租约）；`start(now=None) -> StartReport(now, missed, recovered, persist_error)` 可显式重跑启动恢复；`stop()`；`status(now=None) -> EngineStatus(busy, stopped, manual_busy, manual_reason, active_lease, plan_count, last_error, persist_error)`；`is_busy()`；`active_lease() -> RunLease | None`；
  - 计划管理：`plans()`、`get(plan_id)`、`add_plan(plan)`、`update_config(plan_id, **changes)`（保留运行时字段 `last_*`/`generation`/`last_slot`，活动计划重排下一次）、`remove_plan(plan_id)`、`set_auto_snapshot(plan_id, enabled, *, acknowledged=False)`；
  - 状态机：`enable(plan_id, *, now=None, acknowledge_auto_snapshot=False)`、`disable(plan_id)`、`pause(plan_id, *, now=None)`、`resume(plan_id, *, now=None)`；
  - 执行：`tick(now=None) -> TickReport(now, outcomes)`，`TickOutcome(plan_id, action, started, reason, batch, due_at, slot_id, generation, lease_id, persist_error)`（action：`ran`/`skipped`/`error`）；`run_now(plan_id, now=None) -> RunOutcome(plan_id, started, reason, batch, slot_id, generation, lease_id, persist_error)`；`runner` 契约：`runner(plan, context, scope) -> ScheduledBatchResult`（提供时替代 `execute_plan`，引擎仍负责调度/租约/持久化）。

## 6. 阶段 2 app.py 集成契约（阶段 1 预定义；阶段 2 已实现，见 §10/§11）

- 设置与存储：计划 JSON 交给 `PlanFileStore(default_plan_path())` 或注入临时路径；默认关闭，不自动启用；菜单 `同步 → 定时自动同步…`（建议）打开计划对话框，展示固定 `RUN_WHILE_OPEN_NOTICE`；自动快照开关启用前展示 `AUTO_SNAPSHOT_RISK_NOTICE` 并在确认后传 `acknowledged=True`；持久化不保存凭据；计划文件损坏/旧版本时展示中文错误，禁止静默覆盖（需用户确认后调用 `save(..., overwrite_load_errors=True)`）。
- 引擎生命周期：主窗口启动时创建 `ScheduledSyncEngine(store, identity_for=lambda repo: self.accounts.identity(repo.path, repo.url), scope_for=..., manual_busy=..., runner=None)`；构造已做启动恢复，可再调用 `engine.start()`；仅应用运行期间生效，`closeEvent` 在 `engine.is_busy()` 时拒绝关闭并提示“定时同步正在执行，请等待完成后退出”或等待租约释放后再停止；正常退出调用 `engine.stop()` 后停止 Ticker，退出后停止（不保留后台进程）。不新增常驻服务/系统计划任务。
- 作用域 provider（按计划 `root`，不绑定当前窗口单一根目录）：`scope_for(root)` 需返回包含该根目录 `children`（`self.boundaries` + `self.worktrees`，按根目录过滤/扫描得到）、`ignored`（`self.ignored` 绝对路径，引擎接受绝对路径并规范化）、`workspace_repos`（`self.repos` 中位于该根目录内、未忽略的相对键集合）的 `WorkspaceScope`。若 `root` 不是当前已扫描工作区、扫描尚未完成或无法取得边界 → 返回 `None` 或抛中文异常（引擎拒绝执行并记录中文跳过原因），绝不以“当前根”的边界/忽略集代替其他计划根目录；外部目录项目/同级仓库不进入相对键计划。建议阶段 2 对非当前根计划按需只读扫描该根目录后缓存其边界，或提示用户先切换到该工作区扫描。
- Ticker：推荐 `QTimer` 周期（如每 30 秒）在后台 `QThread`/`Worker` 调用 `engine.tick()`，不得在 UI 线程阻塞；`tick` 返回 `TickReport`，对 `ran` 的结果用信号回主线程写入日志与现有 `SyncResultCenter`，对 `skipped` 记录中文原因（同一跳过原因避免每 tick 刷屏），`error`/`persist_error` 显示中文警告。扫描/预览/执行/确认/下载中由 `manual_busy` 报告为占用（lambda 包含 `self.busy or bool(self.worker) or bool(self.download_worker) or bool(self.scan_token) or self.confirming`），定时触发自动跳过不并发写仓库。
- 手动忙锁：手动操作（预览/执行/确认/下载/规则同步/扫描写操作等）通过现有忙状态报告为 `manual_busy`；手动操作入口（`operate`/`rescan_single`/规则同步/设备设置等）启动前检查 `engine.is_busy()` 或 `engine.status()`，若定时任务正在执行则中文提示并拒绝并发写仓库（或禁用按钮）；`engine.status()` 提供当前执行计划、租约、触发方式、手动忙状态与最近错误。
- 结果映射：`batch.mode` → `MODE_OPERATIONS` 生成 `BatchResult(operation=MODE_OPERATIONS[batch.mode], mode=batch.mode, status="completed", message=..., items=[RepoResult(...)], root=Plan根目录或当前根)`；逐仓用 `item.to_app_dict()` 显式构造 `RepoResult`（`path`/`name`/`mode`/`operation`/`stage`/`category`/`reason`/`suggestion`/`detail`/`preview_result`/`execution_result`/`preview_failed`/`execution_failed`/`commit`），也可利用同名只读属性经 `_external_fields`。日志/结果中心可附加显示触发方式 `batch.trigger_label`、开始/结束时间与 `batch.summary_text()`；结果中心按现有五类显示与重试逻辑工作（失败可重试、冲突人工处理、跳过无重试）。
- 手动重试映射：定时批次写入 `BatchResult.mode = "sync"`（默认模式）或 `"sync_snapshot"`（自动快照模式），`op` 与 `MODE_OPERATIONS` 一致；现有 `retry_failed_batches()`/`retry_failed_item()` 将按该模式重新走 `operate_mode(mode)` 完整预览确认（默认模式重试不再自动快照；自动快照模式重试仍执行快照预览确认），不直接重放定时批次；跳过/冲突项不会进入失败重试。重试前的 `batch.root` 若与当前根不同沿用现有中文警告。
- 立即试跑：对话框/菜单在后台线程调用 `engine.run_now(plan_id)`；`started=False` 的中文原因直接提示（暂停/忙/手动占用/已停止/作用域不可用），`started=True` 的结果按批次写入日志与结果中心；不改变未启用计划的启用状态，不弹交互授权。
- 逐仓详情：保留 `reason`/`suggestion`/`detail`（含提交哈希、远端核对、跳过原因、大文件明细、排除项统计、保留本地快照说明），不截断诊断。
- 与并行文档 worker 的文件边界：`README.md`/`docs/`/`CONTEXT.md`/`version.py` 由其维护；本阶段只提交 `scheduled_sync.py`、`test_scheduled_sync.py`、本规格。（阶段 1 边界记录；阶段 2 与最终文档收尾已完成。）

## 7. 测试与验收

- 测试文件 `test_scheduled_sync.py`，使用临时目录、临时 Git 配置（`GIT_CONFIG_GLOBAL`/`GIT_CONFIG_NOSYSTEM`）、本地裸仓、假时钟/假本地时区；结束后清理临时目录；不访问网络/真实仓库；`PlanFileStore` 始终使用临时路径；大文件用 `truncate` 稀疏文件。
- 覆盖矩阵：
  1. 计划默认值、持久化/重载、未知字段（含嵌套）保留、原子写、损坏/旧版本/校验错误中文原因且阻止覆盖、凭据字段（含嵌套）拒绝与不落盘、自动快照默认关闭/风险文案/启用确认、严格类型与选项注入校验；
  2. 间隔/每日下次时间（注入时区与系统本地）：跨午夜、周末、闰年 2 月 29 日、DST 春季不存在时刻与秋季重复时刻（第二个 01:15 之后取第二次 01:30，再次过去顺延次日）；启用/禁用/暂停/恢复幂等；暂停不触发、恢复不补跑；
  3. 可控时钟：未到点不触发、到点触发、重复 tick/唤醒不重复、休眠跨多槽位只跑一次且 next 严格未来、每日同日多次不重复、时钟回拨不双跑、关闭期间错过不自动补跑（构造/`start` 恢复）、重启后仅排未来、槽位预留持久化与崩溃恢复、预留写失败不产生 Git 副作用、结果写失败保留内存状态、执行中暂停/禁用不被完成回写覆盖；
  4. 单飞/防重入/租约：两线程同时 tick/run_now 屏障同步只执行一次、执行中 tick/run_now/其他计划跳过不排队、手动忙锁跳过并记录中文原因、provider 异常按占用、异常释放租约、`status`/`is_busy`/`active_lease` 查询、generation/slot/lease 标识与 `stop()`；
  5. 真实双端隔离仓：本地领先推送成功并核远端；远端领先安全快进；一致无需同步；分叉跳过且无强推/无合并/远端不变；MERGE_HEAD 冲突与待提交跳过；目标分支/远端变化跳过；>10 MiB 已提交文件（首次推送、中途添加后删除、10 MiB 边界）跳过并给仓库/提交/路径/大小/建议且远端不变、历史不改写；认证失败/网络异常按仓失败/跳过、其他仓继续且无交互；缺失/忽略/未选定/符号链接越界仓库不静默成功；父子嵌套子仓先于父仓；`scope_for` 缺失/抛异常拒绝执行；命令审计无 `--force`/`reset --hard`/`clean`/`stash`/`rebase`/`pull`/自动 `merge --ff`（仅 `--ff-only`）；
  6. 自动快照模式：脏仓库远端未领先时快照并推送，排除忽略/构建/密钥/>10 MiB/图片规则（合规图片可提交、超限图片排除）/部分暂存与已暂存排除项阻止；远端领先/分叉/冲突不产生快照或合并；快照后远端变化跳过并保留本地快照；快照后已提交大文件复核阻止推送；无合规改动不产生空提交；干净仓库按默认规则；未出生/空远端首次快照推送；钩子/提交后异常保留本地提交且不推送；
  7. 结果分类/计数/摘要/开始结束时间/触发方式/模式映射与 `to_app_dict()` 键与 `RepoResult` 字段一致，部分成功/空批次/`unselected` 不误报全部成功；手动 `relay.preview_snapshot`/`save_snapshot`/`preview`/`publish` 路径未受影响。
- 验证命令：`~/.venvs/reporelay/bin/python -m py_compile *.py`、`git -c core.whitespace=cr-at-eol diff --check`、`QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v`（含基线 204 项与新增测试，记录总数/通过/跳过/耗时）。

## 8. 代码前规格预审记录

- 预审范围：`AGENTS.md`/`CLAUDE.md` 第 5 节、`CONTEXT.md`、`README.md`、`docs/开发状态.md` 顶部、`scheduled-sync.md` 草案、`spec.md`、`performance.md`、`batch-results.md`、`retry-failures.md`、`committed-large-files.md`、`device-status.md` 相关段落，以及 `relay.py`、`large_files.py`、`accounts.py`、`app.py` 中 `RepoResult`/`BatchResult`/`SyncResultCenter`/`_external_fields`/`operate`/`approve`/`retry_*`/`closeEvent` 相关实现、`test_relay.py`/`test_large_files.py` 测试模式。
- 审查来源：环境无 `spawn_teammate`，按 AGENTS 第 5 节降级为只读子智能体 `spec-reviewer`（Explore，只读审查、未修改任何文件；结论已注明限制）。
- 审查结论：规格方向与阶段边界正确、需求覆盖较全，但初稿存在 6 项阻塞：①执行路径与 `relay.publish`/`integrate` 真实行为不一致（自写 push 缺安全复核、`integrate` 在 `left>0` 会合并）；②每日时区/DST 不可测试且重复时刻可能生成过去时间；③槽位/租约/结果持久化顺序与执行中暂停禁用回写未定义；④provider 绑定当前窗口根目录、跨工作区/未扫描丢失边界保护；⑤异常到五类结果缺少固定映射；⑥引擎/持久化/返回值 API 表面未定义。
- 冲突处理决定（已全部纳入正文）：
  1. 推送统一复用 `relay.preview` + `large_files.check_committed_large_files` + `relay.publish`（含推送前复 fetch、实际 head 大文件复核、无 force、ls-remote 核对、推送后 inspect）；快进改为自实现 `_fast_forward_only`（复核 `ahead==0,behind>0`、复用 `relay.integrate` 的路径/工作树/重叠保护、命令固定 `merge --ff-only`，绝不调用会合并的 `relay.integrate` 分支）；自动快照用 `relay.preview_snapshot` + `relay.save_snapshot`（取实际新 head）+ 大文件复核 + 远端复核 + `relay.preview`/`publish`，`preview_snapshot` 的空 `upstream` 由本轮 fetch 哈希替换。
  2. 新增可注入 `LocalTime` 适配器与 `fold=0/1` 双候选算法，保证每日调度严格未来、可移植测试 DST；默认系统本地时区。
  3. 副作用前原子预留 `last_slot`/`generation`/运行租约/推进 next 并持久化；预留失败不执行；完成按最新计划状态回写，不覆盖执行中暂停/禁用；崩溃恢复消费未完成槽位并记录中文跳过；UI 配置修改走 `update_config` 保留运行时字段。
  4. 引擎改为按计划 `root` 的 `scope_for(root) -> WorkspaceScope | None` 获取 children/ignored/workspace_repos；缺失/异常拒绝执行并记录中文原因；明确外部/同级仓库不在相对键模型内。
  5. 新增 §4.2 异常/阻止条件到分类/动作/建议的固定映射表，区分可跳过阻止条件与真实故障，以及认证/网络/拒推关键字；冲突动作记为跳过、分类为冲突。
  6. 新增 §5.2 完整 API 表面（构造函数、状态机、tick/run_now 返回值、runner、status/lease、持久化损坏阻止覆盖等），§6 补充 Ticker 后台信号、扫描/关闭时手动忙与关闭语义、重试映射与 `to_app_dict()` 字段。
- 采纳的其余建议：默认模式严格干净定义及差异说明；脏仓库自动快照遇远端领先/分叉一律跳过；允许自动快照在远端为空时首次提交推送；无合规改动的结果表达与计数；间隔采用锚点网格避免执行耗时漂移；enable/disable/pause/resume 幂等与状态不变量；严格类型/选项注入/符号链接/凭据递归校验；未知文档/嵌套字段保留与损坏文件阻止保存；结果字段语义与空批次/`unselected` 的 `all_success=False`；子仓先于父仓排序；忽略项不进入 `unselected`；测试隔离与大文件稀疏化；补充并发屏障、执行中暂停/禁用、留存恢复、DST、工作区隔离、命令审计与手动路径回归测试。
- 未决冲突：无；验证入口见 §7（py_compile、diff --check、离屏全量 unittest）。


## 9. 阶段 1 实现与验证记录（2026-12-28）

- 新增文件：`scheduled_sync.py`（计划模型与校验、JSON 原子持久化/可注入存储、本地时区与 DST 友好的下次时间计算、状态机、副作用前槽位/代次/租约预留与崩溃恢复、单飞/手动忙守卫、默认模式与自动快照执行策略、逐仓结果与批次摘要、app.py 映射字段）、`test_scheduled_sync.py`（20 项隔离测试）、本规格。
- 未修改 `app.py`、`relay.py`、`large_files.py`、`accounts.py`、`README.md`、`docs/`、`CONTEXT.md`、`version.py`、`test_app.py`、`test_relay.py` 及其他既有规格；未构建、未打 tag、未发布 Release、未触发 `Windows Release`、未操作用户真实仓库或真实计划。
- 关键落地点：推送复用 `relay.preview` + `large_files.check_committed_large_files` + `relay.publish`（推送前复 fetch、实际 head 大文件复核、无 force、ls-remote 核对与推送后 inspect）；快进使用自实现 `_fast_forward_only`（复核 `ahead==0, behind>0`、复用 `relay.check_children`/`guard_worktrees`/路径重叠与干净检查，命令固定 `merge --ff-only`）；自动快照使用 `relay.preview_snapshot` + `relay.save_snapshot`（取实际新 head 复核大文件）+ 重新 fetch 核对远端 + `relay.preview`/`publish`；`scope_for(root)` 按计划根目录提供 `WorkspaceScope`，缺失/不匹配拒绝执行并记录中文原因；结果五类与动作、`sync`/`sync_snapshot` 模式及 `to_app_dict()` 供阶段 2 直接映射 `BatchResult`/`RepoResult` 与手动重试。
- 新增测试要点：
  1. `ModelAndTimeTests`（5 项）：默认关闭/自动快照风险确认、严格类型与选项注入校验、凭据键（含嵌套）拒绝且不落盘、未知字段与文档扩展字段保留、原子文件存储与符号链接/损坏/旧版本阻止覆盖、间隔/每日跨午夜/周末/闰年与 DST 不存在/重复时刻、暂停不排期。
  2. `EngineSchedulingTests`（7 项）：默认关闭、启用/禁用/暂停/恢复幂等与持久化重载、到点/未到点/重复 tick/休眠跨多槽位只跑一次且 next 严格未来、时钟回拨不双跑、每日同日不重复、重启错过不补跑、崩溃租约恢复、立即试跑（未启用/启用/暂停/停止）、并发双线程单飞、执行中 tick/立即试跑/其他计划互斥不排队、手动忙锁（含 provider 异常）、执行异常释放租约、预留写失败无副作用、结果写失败保留内存、执行中暂停/禁用不被覆盖、作用域不可用/根不一致跳过、`update_config` 保留运行时字段与删除计划。
  3. `GitExecutionTests`（8 项）：本地领先普通推送并核对远端、远端领先安全快进、一致无需同步、分叉跳过且远端/本地/历史不变、冲突与 `MERGE_HEAD` 待提交跳过、目标分支变化跳过、默认模式脏仓库跳过、缺失/忽略/未选定不静默成功、子仓先于父仓、已提交大文件首次推送/中途增后删/10 MiB 边界/自动快照后复核保留本地快照、认证失败与远端不可达按仓失败且其他仓继续、自动快照排除忽略/构建/密钥/>10 MiB/合规图片、部分暂存与已暂存排除项阻止、仅有排除项不产生空提交、脏仓库远端领先/分叉跳过、快照后远端变化保留本地快照、自动快照冲突跳过、干净仓库默认推送、未出生分支首次快照推送、手动快照/同步路径可用、`to_app_dict()` 字段与空批次/部分失败不误报全部成功、命令审计无 `--force`/`reset --hard`/`clean`/`stash`/`rebase`/`pull` 且仅 `--ff-only`。
- 验证命令与结果（macOS，Python 3.10.20，Git 2.50.1）：
  - `~/.venvs/reporelay/bin/python -m py_compile *.py`：通过。
  - `git -c core.whitespace=cr-at-eol diff --check`：通过。
  - `QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v`：全量 224 项（基线 204 项 + 新增 20 项），223 项通过、1 项跳过（`test_windows_updater_script_replaces_files_and_cleans_stale_internal`，Windows 原地替换脚本实测），耗时 196.606 秒，OK。
- 已知限制与待验证：真实 GitHub 网络（SSH/gh 授权、私有远端）、Windows 实机与大型仓库/大文件历史耗时待现场验证；阶段 2 已完成 `app.py` 接入 `PlanFileStore`/计划对话框/Ticker/手动忙锁/结果中心映射并处理跨根目录作用域与关闭语义（见 §10/§11）；本阶段当时未改版本与文档入口（后续阶段与文档收尾已完成）。


## 10. 阶段 2 集成方案与规格预审记录（2026-12-28）

### 10.1 集成分支与合并

- 在当前 worktree 从 `0b66d6f`（`SYNTEC-20104411/reporelay-026-core`）创建/保持 `SYNTEC-20104411/reporelay-026-integration`，并 `git merge --no-ff origin/SYNTEC-20104411/reporelay-026-docs` 合并 docs/版本提交 `8f87f51`（无冲突；带入 `version.py=0.26.0` 与 0.26.0 README/docs 目标说明）。不覆盖原 core 分支与 PR #12，不回退 0.25/0.26 文档或核心提交。
- 本次不改动 `README.md`、`docs/开发状态.md`、`docs/开发记录.md`、`version.py`、`CONTEXT.md`、`relay.py`、`large_files.py`、`updater.py`、`build_win.py`、`.github/workflows/release.yml`；文档最终收尾由后续文档 worker 负责（已完成，见 `docs/开发状态.md` 与 `docs/开发记录.md`）。

### 10.2 预审范围、来源与结论

- 预审范围：`AGENTS.md`/`CLAUDE.md` 第 5 节、`CONTEXT.md`、`README.md` 0.26.0 段落、本规格 §5/§6/§7/§8/§9、`batch-results.md`/`retry-failures.md`/`committed-large-files.md`、`scheduled_sync.py` 核心 API、`app.py` 中 `Window`/`SyncResultCenter`/`operate`/`approve`/`retry_*`/`rescan`/`rules`/`project`/`closeEvent` 等实现，以及 `test_app.py`/`test_device_integration.py`/`test_key_wizard.py`/`test_scan_performance.py`/`test_scheduled_sync.py` 测试夹具。
- 审查来源：本环境无 teammate/`spawn_teammate`，按 AGENTS 第 5 节降级派发只读子智能体 `spec-reviewer`（Explore，只读、未修改任何文件）；结论已注明该限制。
- 审查结论：集成方向与 §6 契约一致，但指出 5 项阻塞与若干需定案/补充项；处理决定如下（均已纳入实现与测试）：
  1. **默认计划路径/默认 30s QTimer 隔离（B1）**：`Window` 新增关键字注入 `plan_path`/`scheduled_store`/`scheduled_clock`/`scheduled_local_time`/`scheduled_tick_ms`（`plan_path` 优先于 `default_plan_path()`；`scheduled_store` 优先；`scheduled_tick_ms<=0` 不启动 QTimer）。为避免既有离屏测试读取/写入真实用户计划文件或误触真实定时同步，对现有测试的 7 处 `Window(...)` 构造最小适配为临时计划路径 + `scheduled_tick_ms=0`（`test_app.py` 2 处、`test_device_integration.py` 2 处、`test_key_wizard.py` 2 处、`test_scan_performance.py` 1 处），未改变任何既有断言；说明见本节与汇报。
  2. **覆盖带加载错误计划文件的原子性（B2）**：在 `scheduled_sync.py` 最小新增 `ScheduledSyncEngine.overwrite_plans(plans)`：校验计划且无活动租约后调用 `store.save(ordered, overwrite_load_errors=True)`，仅在保存成功后清理 `load_errors`/`last_error`/`persist_error`，失败保持原内存计划与阻塞状态；不先调用 `clear_load_errors()`。对话框在损坏 JSON/旧版本/单计划无效时展示中文错误并阻止静默保存，用户 `QMessageBox.question` 显式确认后经该接口覆盖；符号链接文件仍中文报错；补充核心测试 `test_overwrite_plans_clears_load_errors_and_blocks_bad_file`。
  3. **手动忙原子守卫与重入（B3）**：在 `scheduled_sync.py` 最小新增 `begin_manual(reason)`/`end_manual()`（同一引擎锁内与租约预留互斥；`_manual_busy_reason()` 优先返回手动占用，供 `status()` 与 tick/run_now 使用）。`Window` 用可重入 `_manual_guard_depth` + `_manual_guard` 装饰器覆盖手动写入口（`operate`/`approve`/`retry` 经 `_retry_busy`、`rescan`/`rescan_single`/`finish_merge_for`/`abort_merge_for`/`choose_restore`/`edit_rules`/`sync_rules`/`setup_project`/`send_project`/`finish_project`/`load_manifest`/`open_worktree_clean`/`prompt_update`/`install_update`、`single(..., guard=True)`；规则同步预览对话框另加短暂守卫；`open_device_preview` 提前检查并拒绝）。被拒时中文提示并记录日志，不启动手动 worker；补充核心测试 `test_manual_guard_blocks_tick_and_rejects_during_active_lease`。
  4. **关闭竞态与线程生命周期（B4）**：显式跟踪 `scheduled_tick_worker`/`scheduled_run_worker` QThread；`closeEvent` 在 `self.worker`/`download_worker`、`engine.is_busy()` 或任一 scheduled 线程仍 `isRunning()` 时 `event.ignore()` 并中文提示“定时同步正在执行，请等待完成后退出”，且**不调用** `engine.stop()`；仅完全空闲时停止 QTimer、关闭计划对话框、调用 `engine.stop()` 后接受关闭，不长时间阻塞等待；`install_update` 在 `QApplication.quit()` 前停止定时器与引擎。
  5. **作用域/凭证线程边界与根路径规范化（B5）**：`Window` 新增 `scan_ready` 状态（`invalidate()`/取消扫描置假，扫描 `done()` 完成置真；快照同时检查 `scan_token is not None`），在启动 tick/run_now 前于主线程生成不可变 `ScheduledWorkspaceSnapshot`（root/scan_ready/scanning/boundaries/worktrees/ignored/repos 路径/账号克隆），通过 QThread 线程局部上下文供后台 `_scheduled_scope_for(root)` 与 `_scheduled_identity_for(repo)` 只读；非当前根/未扫描/扫描中/根不一致一律返回 `None`，绝不以当前根边界替代；根路径以 `Path.resolve()`（非符号链接存在路径）+ `normpath` 规范化并用 `normcase` 比较，作用域根满足引擎字符串校验。
  6. **结果映射与重试（D1）**：定时/立即试跑批次经 `to_app_dict()` 显式构造 `RepoResult`（`stage=执行阶段`、`preview_failed=False`、`execution_failed=(冲突/失败)`、`commit` 等），`BatchResult(mode=sync/sync_snapshot, operation=MODE_OPERATIONS, root=计划根, status=completed, message="触发方式 … · 开始 … · 结束 … [· 未选定 N 个] [· 批次说明]")` 并调用 `_publish_batch_result`；不覆盖既有手动批次测试断言；定时冲突不弹模态框，只写入日志/结果中心（冲突行保留“需人工处理冲突”静态提示，不自动重试）；失败项经现有 `retry_failed_batches()`/`retry_failed_item()` 按原模式重新预览确认并回写 `BatchResult`；其他根重试沿用现有“工作目录已切换”中文警告。~~定时完成不自动改写主表 `repos/rows`，用户可重扫/单仓重扫（已知范围）~~（此结论已由 §12 第 3 条审查修复修订：定时/立即试跑批次对白名单动作安全刷新主窗口 `self.repos`/`row_states` 缓存；见 §12.4）。
  7. **对话框保存/启用流程（D2）**：新计划会话固定 `plan_id`；预览状态包含计划编号/根/仓库集合/分支/远端/目标/调度/自动快照；任一配置编辑或切换/保存后预览失效；启用必须先预览匹配再 `QMessageBox.question` 确认，取消不保存不启用；新计划默认禁用，新建计划启用走 `add_plan` + `enable(acknowledge_auto_snapshot=...)`（失败回滚删除）；已存在计划配置变更/自动快照变更/启用分别使用 `update_config`/`set_auto_snapshot(..., acknowledged=...)`/`enable(..., acknowledge_auto_snapshot=...)`，执行中由引擎中文拒绝；自动快照勾选弹 `AUTO_SNAPSHOT_RISK_NOTICE` 确认，取消回退勾选，加载已开启自动快照计划重新展示风险文案并在保存/启用时确认；额外提供“停用计划”“删除计划”（确认后 `disable`/`remove_plan`）与 `QFileDialog` 非当前根选择（预览提示作用域不可用并要求切换扫描）；加载计划保留当前工作区未在计划内的仓库供增选，计划中已忽略/缺失键保留勾选并在预览提示。
  8. **手动忙与状态语义（D3/D4/D5）**：`_scheduled_manual_busy_reason()` 使用 `scan_token is not None`（修正 Event 真值陷阱）及 `busy/worker/download_worker/confirming` 中文原因；定时执行不设置 `self.busy`，界面保持可用，结果中心重试按钮在定时执行时由 `_retry_busy()` 中文拒绝而非隐藏；跳过原因按 `(plan_id, reason)` 去重、执行后清理，`error`/`persist_error` 同样去重；引擎构造日志记录启动恢复 missed/recovered 与加载错误；对话框非模态单例、关闭置空；QThread 信号 `Signal(object, object)` 回主线程更新日志/结果中心/对话框，线程内捕获全部异常并中文告警，网络/远端异常不阻塞 UI；时间显示统一使用注入 `local_time`/`clock`。

### 10.3 集成实现要点

- 菜单「同步 → 定时自动同步…」（`Window.scheduled_action`）打开非模态单例 `ScheduledSyncDialog`：固定醒目 `RUN_WHILE_OPEN_NOTICE`；计划下拉/新建/停用/删除；工作区路径/选择目录/当前工作区；当前工作区未忽略仓库复选列表；分支/远端/目标分支；间隔分钟或每日 `HH:MM`；自动快照开关与风险文案；预览/保存/启用/暂停/恢复/立即试跑/取消按钮；运行状态、下次/上次时间、上次摘要、最近跳过、引擎错误、上次逐仓结果表（仓库/分类/动作/原因/建议/详情/提交/时间/触发）与反馈提示。
- `Window` 启动创建 `PlanFileStore`（注入或 `default_plan_path()`）与 `ScheduledSyncEngine(store, clock, local_time, identity_for=_scheduled_identity_for, scope_for=_scheduled_scope_for, manual_busy=_scheduled_manual_busy_reason, runner=None)`；构造/启动恢复日志写入主窗口日志；QTimer 默认 30 秒触发后台 `ScheduledTickWorker` 调用 `engine.tick()`；`start_scheduled_run` 启动 `ScheduledRunWorker` 调 `engine.run_now(plan_id)`；结果经 `_handle_scheduled_batch` 写入日志、`SyncResultCenter` 与对话框；定时同步引擎无后台常驻服务/系统计划任务。
- 作用域：`WorkspaceScope(root=计划根, children=boundaries+worktrees 中位于根目录下者, ignored=self.ignored 绝对路径, workspace_repos=self.repos 中位于根目录下且未忽略的相对键)`；非当前根/扫描中/扫描未完成返回 `None`，由引擎记录中文“工作区作用域不可用：工作区尚未扫描或根目录已切换…”并消费槽位；切换窗口工作区重新扫描后即可执行该根计划。
- 结果映射：`_scheduled_batch_to_result` 构造 `BatchResult`/`RepoResult`；`message` 含触发方式、开始/结束时间、未选定数量与批次说明；`_handle_scheduled_batch` 逐项写日志（中文原因首行）并更新 `scheduled_last_batch`/`scheduled_last_batches` 供对话框补充完整详情；重启后对话框仅能显示 `last_results` 摘要并注明详情未保留。
- 手动互斥：`_manual_guard` 装饰器 + `_retry_busy` + `open_device_preview` 检查；立即试跑在后台线程受引擎暂停/租约/手动占用/单飞约束，`started=False` 原因显示在对话框反馈区并写日志；同一计划不并发、重复 tick 不新建线程。
- 改动文件清单：`app.py`（新增 `ScheduledWorkspaceSnapshot`、`_manual_guard`、Window 定时同步生命周期/作用域/结果映射/手动守卫/关闭语义、`ScheduledTickWorker`/`ScheduledRunWorker`/`ScheduledSyncDialog`、少量既有入口装饰器与 `single(..., guard=True)`）、`scheduled_sync.py`（新增 `begin_manual`/`end_manual`/`overwrite_plans` 及 `_manual_flag`）、`test_scheduled_sync.py`（新增 `ManualGuardAndOverwriteTests` 2 项）、新增 `test_scheduled_integration.py`（11 项）；既有测试 4 个文件仅做临时计划路径/禁用定时器的最小隔离适配；本规格追加记录。未改 `README.md`/`docs/`/`version.py`/`CONTEXT.md`/`relay.py`/`large_files.py`/`updater.py`/`build_win.py`/`.github/workflows/release.yml`。

## 11. 阶段 2 实现与验证记录（2026-12-28）

- 新增测试（`test_scheduled_integration.py`，11 项，全部离屏 Qt、临时仓库/本地裸远端/临时 `PlanFileStore`/可控时钟）：
  1. `test_menu_dialog_notice_defaults_repo_list_preview_and_cancel`：菜单/对话框、固定运行期提示、默认关闭/自动快照关、未忽略仓库列表、未选/未预览校验、预览摘要含工作区/仓库/分支/远端/调度/下次时间/默认模式/未选定提示、每日时间与分支/远端校验中文错误、取消不保存、对话框复用。
  2. `test_preview_enable_cancel_persist_risk_and_restart_recovery`：未预览不能启用、启用确认取消不保存不启用、自动快照勾选取消回退/确认风险文案、关闭自动快照启用默认配置、新建计划保存默认关闭、持久化 JSON 重载、重启关闭期间错过槽位不补跑并中文提示、对话框恢复状态。
  3. `test_corrupt_and_old_version_plan_errors_block_silent_overwrite`：旧版本与损坏 JSON 中文错误展示、取消覆盖文件不变且保持阻塞、显式确认覆盖后有效版本文件且错误清理。
  4. `test_pause_resume_run_now_disable_delete_and_status_ui`：暂停/恢复/停用/删除确认与状态文案、暂停时立即试跑拒绝、立即试跑成功映射结果中心与对话框上次时间/摘要/逐仓结果。
  5. `test_background_tick_mapping_interval_daily_sleep_wake_and_rollback`：后台 tick 不阻塞 UI、重复触发不新建线程、到点执行更新下次/上次时间与逐仓结果、结果中心映射与摘要触发方式、重复 tick/休眠跨多槽位只跑一次/时钟回拨不双跑、每日下次时间。
  6. `test_manual_busy_skip_dedup_manual_guards_run_now_and_close_busy`：手动忙跳过中文原因且不排队不写仓库、相同跳过原因日志去重、定时租约中手动入口/规则同步/重扫/重试中文拒绝、立即试跑被租约与手动忙拒绝、定时执行中关闭被拒且不停止调度器、空闲关闭停止 Timer 与引擎。
  7. `test_default_mode_mixed_batch_result_center_mapping_and_retry`：双端隔离仓混合 10 仓（本地领先普通推送、远端领先安全快进、一致无需同步、脏仓跳过、分叉跳过、已提交 >10 MiB 跳过给路径/提交/大小/建议、目标分支变化跳过、认证私钥失败、网络不可达失败、合并冲突）结果五类计数/摘要/详情/远端核对/本地与远端不变/无合并强推；结果中心按钮/冲突静态提示/无失败可重试提示；修复失败仓后「仅重试失败仓库」只处理失败项并按原模式重新预览确认回写；成功/无需同步/跳过/冲突项不重复处理且冲突现场保留。
  8. `test_auto_snapshot_mixed_batch_exclusions_blockers_and_remote_change`：自动快照风险确认后启用；脏仓快照并推送沿用忽略/构建/密钥/>10 MiB/图片规则与排除统计；部分暂存、已暂存排除项、仅有排除项不产生空提交、脏仓远端领先/分叉跳过；快照后远端变化保留本地快照不推送；所有跳过项远端与本地状态核对。
  9. `test_auto_snapshot_post_check_large_file_blocks_push_and_keeps_snapshot`：快照后已提交大文件复核阻止推送、保留本地快照、远端不变、历史不改写（仅在本地追加提交）。
  10. `test_auto_snapshot_failed_retry_preserves_snapshot_mode`：自动快照批次失败后修复远端，经结果中心按 `sync_snapshot` 原模式重新预览确认并快照推送，批次模式/操作名保持。
  11. `test_scope_cross_root_unscanned_ignored_and_external_no_fallback`：当前根 `WorkspaceScope` 字段/孩子过滤/忽略绝对路径/外部项目排除；扫描中/未扫描/其他根返回不可用；已忽略仓库计划预览提示与立即试跑中文跳过；跨根计划 tick/立即试跑拒绝且不误用当前根边界、不写其他根仓库；切换到该工作区扫描后正常执行。
- 既有核心回归：`test_scheduled_sync.py` 新增 `ManualGuardAndOverwriteTests` 2 项（手动守卫阻塞 tick/租约中拒绝手动/结束后恢复；覆盖保存清理加载错误与阻止无效/符号链接）；原有 20 项核心测试全部通过。
- 验证命令与结果（macOS，Python 3.10.20，Git 2.50.1）：
  - `~/.venvs/reporelay/bin/python -m py_compile *.py`：通过。
  - `git -c core.whitespace=cr-at-eol diff --check`：通过。
  - `QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v`：全量 237 项（基线 204 + 核心 20 + 新增核心 2 + 新增集成 11），236 项通过、1 项跳过（`test_windows_updater_script_replaces_files_and_cleans_stale_internal`，Windows 原地替换实测），耗时 239.733 秒，OK。
- 旧功能回归：0.24.0 三项 P0（结果中心/失败重试/已提交大文件检查）、0.25.0 多设备状态总览与设置、扫描性能/取消/代次/全量复扫/同步前实时复核、规则同步、建仓、清单与既有 204 项基线断言全部通过；现有测试仅做上述临时计划路径/关闭定时器隔离适配。
- 已知限制与待验证：
  - 跨根计划仅支持当前已扫描工作区执行（其他根需切换到该工作区扫描；未实现按需只读扫描其他根缓存）；已忽略/缺失仓库键在预览提示，执行时跳过；外部/同级仓库不进入相对键计划。
  - ~~定时完成不自动刷新主表仓库行状态（分支/待推展示可由重新扫描更新）~~（已由 §12 修订：仅对推送/快进/快照并推送/仅快照未推送动作在当前 root 下安全刷新受影响仓库缓存；表格/结果中心/勾选不变）；定时冲突不弹模态冲突对话框，按结果中心静态提示与日志处理。
  - 重启后对话框上次逐仓详情仅能显示 `last_results` 摘要（本次运行内存中可显示完整详情）；`last_results` 不含逐仓时间，按计划级上次时间与触发方式展示。
  - 真实 GitHub 网络（SSH/gh 授权、私有远端）、双端真实仓库定时执行、真实睡眠/唤醒与跨设备表现、Windows 实机行为及绿色包在线更新仍待现场验证；未执行真实用户计划、未操作用户真实仓库、未上传设备信息、未改规则文件、未打 tag、未发布 Release、未触发 `Windows Release`、未批准或合并 PR。


## 12. 第 2/2 轮：合并 main、PR #13 四条审查修复与综合查漏（2026-12-29）

### 12.1 合并 main 6e4c491 与冲突处理

- 在 `SYNTEC-20104411/reporelay-026-integration`（当时 head `cf6597a`）`git merge --no-ff origin/main`（合并提交 `0d5db9c`），将产品经理已合并的第一轮 0.25.0 集成 PR #10（`6e4c491`，含 `b44f43f`/`9883b9a`/`de94f26`/`efdd678` 与文档 `cc6f64f`/`8ca8866`/`eca5ae4`）合入本分支；不强推、不 rebase、不删除 PR #11/#12 分支。
- 冲突文件与解决：
  1. `app.py` `closeEvent`：同时保留 0.26 定时同步忙碌拒绝/停止定时器/关闭定时对话框与 main 的多设备延迟关闭（`_close_after_device_refresh`/`has_pending_workers`/安全收尾）；`invalidate()` 的 main 设备取消刷新与 0.26 `scan_ready=False` 自动合并保留。
  2. `tools/scan_bench.py`（由 main 从根目录迁移，根目录不再保留 `scan_bench.py`）：保留 main 的 `sys.path` 仓库根注入与 `tools/` 运行入口，同时保留 `39ca3bd` 的临时 `plan_path=root.parent / f"scheduled-sync-{size}-{n}.json"` 与 `scheduled_tick_ms=0` 隔离；`test_scan_performance.py` 保留 main 的迁移/子进程断言与 0.26 哨兵测试并改为 `from tools import scan_bench`，同时保留两者全部断言。
  3. `.scratch/reporelay-sync/device-status.md`、`scan-performance.md`：保留 main 第 1/2 轮总览生命周期/基准迁移记录与 0.26 追加/§3 衔接记录；`scan-performance.md` 0.26 段落路径同步为 `tools/scan_bench.py`。
  4. `docs/开发状态.md`、`docs/开发记录.md`：保留 main 的 0.25.0 8 条审查修复/最终独立盲验事实与历史，同时保留 0.26.0 章节与记录（`version.py` 保持 `0.26.0`）；本分支未再追加其他文档正文，最终文档由后续 Copilot worker 统一收尾。
- 保留证据：第一轮 8 项修复相关 `device_ui.py`/`device_status.py`/`app.py` 代码与 `test_device_*`/`test_app`/`test_device_integration` 全部保留并通过全量回归；0.26 定时自动同步全部功能、17 项集成测试、24 项核心测试与规格均保留；`tools/scan_bench.py` 哨兵测试与子进程隔离测试同时通过。

### 12.2 增量规格预审记录

- 预审范围：`AGENTS.md`/`CLAUDE.md` 第 5 节、`CONTEXT.md`、`README.md` 0.26.0、本规格 §2–§11、`device-status.md` §12–§15、`scan-performance.md` §3、`scheduled_sync.py`、`app.py`、`dsh_pack_ui.py`、`dsh_pack.py`、`tools/scan_bench.py` 及相关测试。
- 审查来源：环境无 `spawn_teammate`，按 AGENTS 第 5 节降级为只读子智能体 `spec-reviewer`（Explore，未修改任何文件；未传模型覆盖参数，沿用父会话原模型配置）。
- 审查结论与处理决定：
  1. **B1 跨功能忙碌/关闭互斥（采纳）**：`_scheduled_manual_busy_reason()` 增加多设备状态总览刷新中（`is_loading`/`has_pending_workers`）中文原因；`_device_busy()` 增加 `scheduled_engine.is_busy()`，`open_device_status`/`open_device_preview`/`open_device_settings` 在定时租约活跃时给中文拒绝提示；设备 provider 的 `busy_now` 随之为真并降级为不 fetch/不上报；`closeEvent` 设备延迟关闭分支在定时空闲时暂停 `scheduled_tick_timer`，重新打开总览取消延迟关闭时恢复定时器，避免延迟关闭期间新 tick 抢占关闭。
  2. **B2 与旧结论冲突（采纳）**：§10.2/§11 原“定时完成不自动刷新主表”的结论加删除线/修订注记，由本节第 3 条审查修复（白名单动作后安全刷新受影响仓库缓存）取代；未删除历史记录。
  3. **D1 就绪作用域（采纳）**：`_RepoExecutor.run` 在忽略检查之后、任何 `linked/exists/inspect/fetch/snapshot` 之前，若 `scope.workspace_repos is not None` 且当前键不在规范化就绪集合内，返回 `跳过/跳过` 中文原因与建议；保持 `workspace_repos=None` 兼容直接构造；忽略原因优先；文案与预览“当前工作区缺失或未就绪仓库”一致。
  4. **D2 DSH 守卫（采纳）**：`Window.open_dsh_pack` 加 `@_manual_guard("DSH 配置打包与同步")`，从 `Dlg.exec()` 之前到对话框关闭/worker 完成/异常/取消/早退全程持有同一 `engine.begin_manual` 标志；新增 `_dsh_pack_dialog` 记录当前对话框并在 `finally` 清理，`closeEvent` 在该窗口仍打开时拒绝关闭并中文提示；已有定时租约时 `_begin_manual_guard` 直接中文拒绝且不构造对话框；不修改 `DshPackDialog`/`dsh_pack_ui.py` 直接实例化行为。
  5. **D3 缓存刷新（采纳）**：新增 `_refresh_scheduled_repos(batch)`，在 `_handle_scheduled_batch` 发布结果后主线程调用；仅处理 action 为 `推送`/`快进`/`快照并推送`/`仅快照（未推送）` 的项；要求当前 root 就绪、非扫描中、无手动 worker/确认/设备刷新、`batch.root` 与当前 root 一致、路径在当前 root 且未被忽略并仍在 `self.repos`/`self.rows`；重新 `inspect`，分支/url/remote/target 不变时更新 `self.repos[path]`/`row_states[path]`，异常保守跳过；不改表格列、勾选、结果中心批次与对象。
  6. **D4 同 tick 多计划（采纳加后置重排）**：`tick` 按 due 排序，依次尝试候选；首个成功预留租约的计划在引擎锁内执行前将其余同一 tick 到期且最新仍到期（enabled/非 paused/next_run<=now）的计划通过 `_consume_skip_locked` 消费槽位：写 `last_slot`、`last_skip_at=now_ts`、中文原因“已有计划 X 在同一轮检查中执行，本次定时同步已跳过，不排队”、推进 `next_run_at`；一旦某计划 `ran` 立即结束本 tick，不在其完成后继续执行后续候选；首个未取得租约（作用域不可用/手动忙/重复槽位/预留失败/已停止）时继续尝试下一候选；首个执行异常仍释放租约且不执行后续；首个执行推进时钟后，由 `_advance_skipped_plans` 对仍满足状态且 `next_run_at <= 当前时钟` 的同 tick 已跳过计划安全重排到严格未来（保留 `last_slot`/`last_skip_at`，不覆盖执行期间暂停/禁用/删除/改配置状态；异常记录 `persist_error`）。`_process_due` 执行段加 `BaseException` 租约清理保护；停止语义保持既有行为。

### 12.3 四条审查修复前复现证据（代码修改前，head `0d5db9c`）

1. **P1 就绪作用域**：用临时本地裸仓与 `WorkspaceScope(root=root, workspace_repos=())` 运行 `engine.run_now`：默认模式下本地领先仓结果为 `成功 · 推送`，远端更新为 `b7b40341`；自动快照模式下脏仓结果为 `成功 · 快照并推送`，本地生成提交 `f511b6dd` 并推送到远端，均未检查就绪集合。对应本任务复现脚本输出：`REPRO1 default_missing_scope: 成功 推送 head b7b40341 remote b7b40341 workspace_repos ()`、`REPRO1 autosnap_missing_scope: 成功 快照并推送 snapshot= f511b6dd remote= f511b6dd dirty_tracked= True`。
2. **P2 DSH 手动互斥**：临时离屏 Window 中 patch `DshPackDialog` 记录 `open_dsh_pack()` 内状态：空闲打开时 `(_manual_guard_depth, engine._manual_flag, manual_busy_reason, engine.is_busy()) == (0, '', '', False)`；手工设置活跃 `RunLease` 后仍成功打开对话框且无警告，输出 `REPRO2 idle open: opened= [(0, '', '', False)] warnings= []`、`REPRO2 active_lease open: opened= [(0, '', '', True)] warnings= []`，证明未持有守卫也不拒绝租约活跃启动。
3. **P2 HEAD 后旧 Repo 缓存**：隔离双端仓库远端领先，定时 tick 快进后实际 HEAD=`dbdc6dae`、`w.repos[p].head` 仍为旧 `1bb27f15`，随后直接 `relay.preview(w.repos[p], ...)` 抛出 `Stop: 仓库已变化，请重新扫描`（`REPRO3 after tick actual_head: dbdc6dae cached_head: 1bb27f15 ...`、`REPRO3 old_repo_preview_error: Stop 仓库已变化，请重新扫描`）。
4. **P2 同 tick 其余计划排队**：两个 interval 60 分钟计划同 `due=1700003600`，假 runner 推进假时钟 600 秒；修复前 tick 返回两条 `ran`（`('a','ran',True,1700003600), ('b','ran',True,1700003600)`），runner 调用为 `('a', 1700003600.0, 1700000000.0), ('b', 1700003600.0, 1700000600.0)`，即第二个计划在首个完成后延迟 10 分钟执行且使用最初 `now_ts`（`REPRO4 outcomes: ...`）。

### 12.4 修复实现、综合查漏与测试

- 实现文件：
  - `scheduled_sync.py`：`_RepoExecutor.run` 就绪集合预检；`ScheduledSyncEngine._process_due(..., other_due=..., skipped_outcomes=...)` 在预留首个租约后消费其余同 tick 到期计划；`tick` 单 tick 最多执行一个计划并回退候选；`_advance_skipped_plans` 后置未来重排；执行段 `BaseException` 租约清理。
  - `app.py`：`open_dsh_pack` 手动守卫与 `_dsh_pack_dialog`/`closeEvent` 保护；`_refresh_scheduled_repos` 并在 `_handle_scheduled_batch` 调用；`_scheduled_manual_busy_reason` 纳入设备总览刷新，`_device_busy` 纳入定时租约，`open_device_status`/`open_device_preview`/`open_device_settings` 中文拒绝定时忙碌；`closeEvent` 设备延迟关闭暂停定时器、重开总览恢复。
  - 规格：本文件 §3.1/§4.1/§10.2/§11 修订注记与本节；`device-status.md` 追加 §16 衔接；`scan-performance.md` 更新 `tools/scan_bench.py` 路径与哨兵测试说明。
- 新增核心测试（`test_scheduled_sync.py` 新增 `ReviewRound2Tests` 2 项）：
  1. `test_ready_scope_precheck_skips_before_git_side_effects`：默认领先推送与自动快照脏仓在就绪集合缺失时均在 `inspect/fetch/preview_snapshot/save_snapshot/publish/run` 前跳过（patch 这些入口抛错断言零调用），远端/本地/未跟踪文件不变；部分就绪时就绪仓推送成功、未就绪仓跳过且继续；忽略原因优先；`workspace_repos=None` 旧契约兼容。
  2. `test_multiple_due_plans_same_tick_consume_others_without_queueing`：2/3 计划同 tick 仅首个 `ran`，其余 `skipped` 中文“同一轮检查/不排队”、`last_slot`/`last_skip_at`/`next_run_at`/generation 正确且无延迟调用；假时钟推进 10 分钟越过 5 分钟周期后已跳过计划 next 仍严格未来；混合 paused/未到期不受影响；首个 runner 异常仍释放租约、后续不执行；首个作用域不可用未取得租约时回退执行下一候选；重复 tick 无重复。
- 新增集成测试（`test_scheduled_integration.py` 新增 6 项，共 17 项）：
  1. `test_catalog_mismatch_ready_scope_skips_default_and_auto_snapshot`：清单地址不匹配使 `display_catalog` 将仓库移出 `self.repos` 后，`_scheduled_scope_for` 不含该键；默认模式与自动快照定时批次均因不在就绪列表跳过，零提交/零推送/零远端变化。
  2. `test_scheduled_refresh_updates_repo_cache_for_manual_followup`：定时快进后 `self.repos[p].head` 与当前 HEAD 一致、其他仓库对象/勾选/行/结果中心批次不变，直接预览及无需重扫的手动 `prepare` 不再报“仓库已变化”。
  3. `test_scheduled_refresh_after_auto_snapshot_and_safe_concurrency`：自动快照仅快照未推送后缓存刷新为本地快照 head，直接 `preview_snapshot` 与后续手动保存快照可用；扫描令牌存在或 `app.inspect` 异常时不覆盖缓存/不崩溃，恢复后仅刷新受影响仓库且结果中心批次保持。
  4. `test_dsh_manual_guard_blocks_tick_rejects_lease_and_releases`：假 DSH 对话框 `exec()` 内验证 `_manual_guard_depth==1`、引擎手动标志/`status().manual_busy`、定时 tick 跳过并记录含“DSH 配置打包与同步/不排队”的中文原因、不产生批次；返回后守卫完全释放且下一槽位正常执行；活跃租约时拒绝构造对话框并中文提示；`exec()` 异常与早退路径均释放守卫。
  5. `test_dsh_export_worker_active_tick_skips_and_guard_releases`：脚本化真实 `DshPackDialog` 与真实 `Worker`、阻塞 `export_dsh_config` 模拟 DSH 导出 worker 活跃，期间定时 tick 跳过（中文原因、generation 0、无批次、导出仍活跃），导出完成后 `.gitignore` 生成且密钥不落同步目录，关闭对话框后守卫释放、下一槽位成功推送。
  6. `test_device_refresh_mutex_and_delayed_close_timer_pause`：设备总览刷新中定时 tick 跳过并记录“多设备状态总览正在刷新”；定时租约活跃时打开多设备状态总览/设置均中文拒绝；设备延迟关闭期间定时器暂停并在重新打开总览取消延迟关闭时恢复，空闲关闭后引擎停止。
- 综合查漏：修复前通过 `gh api repos/lidefender/RepoRelay/pulls/13/comments` 只读核查 PR #13 当前审查评论为 4 条（`5070813801`/`5072839085`/`5072923362`/`5073032196`），无新增；合并 main 后保留第一轮 8 条修复及测试；`tools/scan_bench.py` 与哨兵测试适配完成；`device-status`/`scan-performance` 衔接记录与代码一致；文档最终收尾留给后续 Copilot worker。
- 验证命令与结果：
  - `~/.venvs/reporelay/bin/python -m py_compile *.py tools/scan_bench.py`：通过。
  - `git -c core.whitespace=cr-at-eol diff --check`：通过。
  - `QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v`（正常环境未设置 `GIT_CONFIG_COUNT`/`GIT_CONFIG_PARAMETERS`）：全量 **274 项，273 项通过、1 项跳过**（`test_windows_updater_script_replaces_files_and_cleans_stale_internal`，Windows 原地替换实测），耗时 **314.545 秒**，OK；覆盖 0.24.0 三项 P0、0.25.0 多设备/扫描性能/第一轮 8 条修复、0.26.0 定时同步与本次 4 条审查修复，无 QThread Destroyed 告警、无重复方法覆盖。
  - `HOME=$(mktemp -d) QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python tools/scan_bench.py`（运行后删除临时 HOME）：退出码 0，30/100 仓冷热共 12 行有效、每轮 Git 调用 3 次；真实 `~/.reporelay` 运行前后均不存在，临时 HOME 未生成 `.reporelay`。原始输出：
```
30 1 cold 152.0 195.9 152.0 3
30 1 hot 24.8 58.3 10.5 3
30 2 cold 11.1 62.8 11.1 3
30 2 hot 24.8 59.0 9.6 3
30 3 cold 11.5 64.2 11.5 3
30 3 hot 27.8 62.9 12.0 3
100 1 cold 14.7 172.7 15.4 3
100 1 hot 30.1 170.3 15.4 3
100 2 cold 13.6 178.6 15.2 3
100 2 hot 31.7 170.0 15.9 3
100 3 cold 18.7 181.0 15.9 3
100 3 hot 33.4 172.3 16.7 3
```
    三次中位数：30 冷首行/完成/最大间隔 11.5/64.2/11.5 ms，30 热 24.8/59.0/10.5 ms，100 冷 14.7/178.6/15.4 ms，100 热 31.7/170.3/15.9 ms；与 0.26.0 前次记录和 main 迁移后记录整体持平或略优，未见退化。
- 待确认/限制：真实 GitHub 网络（SSH/gh 授权、私有远端）、Windows 实机、大型仓库与真实睡眠/唤醒待现场验证；跨根计划仍仅当前已扫描工作区执行；定时完成后仅刷新白名单动作的受影响仓库内部缓存，不自动改写表格列/结果中心/勾选，不刷新设备总览；DSH 直接实例化 `DshPackDialog` 无主窗口守卫（经菜单 `open_dsh_pack` 才受定时互斥保护）；`docs/开发状态.md`/`docs/开发记录.md` 文档最终收尾由后续 Copilot worker 完成；未合并、未批准、未打 tag、未发布、未触发 Windows Release 工作流。


## 13. 第 2/2 轮返工：PR #13 第 5 条审查 r5085137140 忽略/恢复管理与定时同步互斥（2026-12-29）

### 13.1 基线、预审来源与结论

- 基线：分支 `SYNTEC-20104411/reporelay-026-integration`，head `533353c`（PR #13 base `main`；已合 main `6e4c491` 与第 2/2 轮前 4 条修复 `6e98ef3`）。
- 增量规格预审：环境无 `spawn_teammate`，按 AGENTS 第 5 节降级只读子智能体 `spec-reviewer`（Explore，未修改任何文件；未传模型覆盖参数，沿用父会话原模型配置）。预审范围：`AGENTS.md`/`CLAUDE.md`、`CONTEXT.md`、`README.md` 0.26.0、本规格 §4.1/§10–§12、`device-status.md`、`scan-performance.md`、`app.py` 忽略/恢复/外部目录/清单/工作区/文件夹信号/手动守卫相关实现、`scheduled_sync.py` 调度与作用域预检、`project_ui.py`、`test_device_integration.py` 及既有忽略/范围测试。
- 审查结论与处理决定：
  1. **冻结快照 ABA 风险（采纳）**：新增 `Window._workspace_epoch` 与 `ScheduledWorkspaceSnapshot.epoch`；`_begin_manual_guard` 成功获取外层守卫及 `_end_manual_guard` 释放到 0 时递增 epoch，`invalidate()` 清空状态与扫描完成置 `scan_ready` 时递增；`_scheduled_scope_for` 对过期 epoch 返回 `None`，并新增 `ScheduledSyncEngine(scope_validator=...)` 可选构造参数（默认 `None`，保持直接构造 `WorkspaceScope` 的核心测试兼容），在 `_process_due` 预留租约前持锁复核 `Window._scheduled_scope_valid()`；失效则消费槽位并返回中文“工作区范围在调度检查期间已变化，未执行定时同步；已跳过本次槽位，不排队”。主线程直接调用引擎时 `_scheduled_scope_valid` 兜底允许（保持调试/直接调用可用）。
  2. **拒绝语义与批次一致性（定案）**：忽略/恢复在定时租约活跃时被共享守卫拒绝且零状态变化；拒绝后仓库仍在启动时的计划/就绪范围内，所以当前批次释放阻塞后仍会按启动时范围处理 A、B（不伪造“忽略成功”的假象）。验证拆分为：A 阻塞期间 ignore/manage 被拒且内存/QSettings/界面零变化；释放后当前批次按启动范围完成 A、B；tick 前已成功忽略 B 则 B 跳过且零 Git 副作用；批次结束后空闲成功忽略 B，则下一轮 B 跳过零副作用；恢复显示后下一轮重新参与。
  3. **folder.textChanged 与 invalidate（采纳）**：`folder.textChanged` 改接 `_folder_changed`；定时 lease 活跃且无守卫时恢复旧文本（`blockSignals` 防递归）、保留 root/rows/selection/QSettings、仅首次中文提示一次避免警告风暴；正常路径更新 accepted 文本并调用 `invalidate()`。`invalidate` 加 `@_manual_guard("修改工作区范围")`，保留扫描中 `cancel_scan()` 既有语义（不套用扫描拒绝）；新增 `_folder_programmatic`/`_folder_change_warning_active` 状态；`rescan` 保留扫描中取消并排队语义；`open_folder`/`choose_root` 加守卫与忙检查，拒绝时不改 folder/root/状态。
  4. **忙策略矩阵（采纳）**：范围管理入口在修改前使用 `_reject_if_range_busy(action)` 统一拒绝定时租约（`_scheduled_busy_message`）、扫描中、手动 worker/下载/确认中，中文原因含具体动作，零状态变化；`save_ignored`/`save_extras` 加防御性装饰器并同样忙碌检查；`rescan`/`invalidate` 保留内部扫描取消/清理语义；`load_manifest`/`choose_restore`/`setup_project` 在文件/选项对话框及 `start()` 前加忙检查，避免扫描中启动 worker 错连 `scan_finished`。
  5. **异步完成回调再取得守卫（采纳）**：`choose_restore` 与 `load_manifest` 的 `restored()` 回调在修改 `accounts`/`extras`/QSettings 前重新 `_begin_manual_guard(...)`，失败则跳过所有修改（含 rescan），`finally` 释放；不再依赖外层装饰器已结束的假设。
  6. **拒绝文案与零状态定义（采纳）**：`_begin_manual_guard` 在引擎租约忙碌时按 action 生成中文提示（“定时同步正在执行（计划…·…），暂不能{action}；请等待完成后重试”），仍保留 `engine.begin_manual` 自身核心文案不变；范围为“业务内存状态、列表、选择、结果、QSettings、磁盘/Git 不变；允许一条中文拒绝日志/提示”。
  7. **QSettings/重扫异常与回滚（定案）**：装饰器 `finally` 保证异常/取消/早退都释放共享守卫；QSettings/重扫异常仅保证释放与后续可用，不承诺已写入的设置回滚（避免在 `QSettings.sync()` 可能静默失败下制造更复杂不一致）；`remove_extra` 的 ignored 写入补充 `settings.sync()`，由 `save_extras` 统一重扫。
  8. **文件对话框持守卫范围（定案）**：`open_dsh_pack`/`manage_ignored`/`choose_root`/`add_external_project`/`make_project`/`choose_catalog_file`/`load_manifest`/`choose_restore` 等模态入口从对话框打开前持有守卫至取消/完成（取消也会消费期间到期的定时槽位，与既有手动/管理守卫语义一致）；配置类同步入口（ignore/remove/add）在动作前立即检查并持守卫。
  9. **display_catalog（不改）**：其为生成器且仅在扫描 `done()` tail 中调用，已有扫描忙保护，不加装饰器避免生成器提前释放守卫。
  10. **测试预期矛盾修正**：按审查建议采用第 2 条一致语义测试；并在 §13.3 记录任务原文“拒绝后 B 仍应无副作用”与“拒绝不改状态”的矛盾处理方式。

### 13.2 第 5 条审查修复前复现证据（head `533353c`）

- 隔离临时双仓 `a`/`b`（`b` 本地落后远端 1 个提交）+ 离屏真实 Window + 计划包含 a、b；patch `relay.inspect` 在 a 阻塞（gate）；a 阻塞期间调用 `w.ignore_project(b)`：
  - 观察结果：`REPRO5 during block: b_in_memory= True persisted_names= ['b'] warnings= ['定时同步任务正在执行（计划 p5 · 定时），暂不能执行手动操作；请等待完成后重试']` —— `ignore_project` 在 `save_ignored()->rescan()` 才被守卫拒绝，但内存 `self.ignored` 与 QSettings 已修改并持久化。
  - 释放 gate 后：`REPRO5 after release: b_head_before= da9b6f7b b_head_after= f0d4ea85 remote= f0d4ea85`；`batch: [('b', '成功', '成功 · 快进 · 已安全快进 1 个提交至 f0d4ea85'), ('a', '无需同步', ...)]` —— 旧作用域快照继续对已“界面忽略”的 b 执行快进并改变本地 HEAD；自动快照模式同理可在旧快照下提交并推送。

### 13.3 修复实现与综合查漏

- `scheduled_sync.py`：`ScheduledSyncEngine.__init__` 新增可选 `scope_validator=None`；`_process_due` 在租约预留前锁内调用 validator，失效则消费槽位并中文跳过。
- `app.py`：
  - 工作区 epoch/作用域校验：`_workspace_epoch`、`ScheduledWorkspaceSnapshot.epoch`、`_scheduled_scope_for` 过期拒绝、`_scheduled_scope_valid` 传给引擎；`_begin_manual_guard`/`_end_manual_guard` 外层获取/释放时递增，`invalidate` 与扫描完成递增。
  - 共享守卫入口：`ignore_project`（忽略仓库）、`manage_ignored`（恢复已忽略仓库）、`save_ignored`（保存忽略设置）、`save_extras`（保存外部目录设置）、`remove_extra`（移除外部目录）、`add_external_path`/`add_external_project`（新增外部目录）、`make_project`/`setup_project`（项目建仓）、`choose_catalog_file`（切换地址清单）、`reset_catalog_file`（恢复默认地址清单）、`open_folder`（切换工作目录）、`choose_root`（选择工作目录）、`load_manifest`（从清单恢复）、`choose_restore`（恢复仓库）、`invalidate`（修改工作区范围）均持同一 `_manual_guard`（共享 `engine.begin_manual` 标志）并在修改状态前执行 `_reject_if_range_busy(action)`；`rescan` 已有 `_manual_guard("扫描工作区")`，保留扫描中取消排队语义；`rescan_single`、`edit_rules`、`sync_rules`、`operate`、`approve`、`retry_*`、DSH 导出、更新安装等既有守卫保持。
  - `_reject_if_range_busy(action)`：定时租约/active lease、扫描中、手动 worker/下载/确认中返回中文拒绝并零状态修改；`_begin_manual_guard` 失败文案包含具体 action。
  - `_folder_changed`：定时租约中恢复旧 folder 文本、不递归、仅提示一次，不修改 root/rows/selection/QSettings；正常编辑保留原 `invalidate` 行为（扫描中仍取消扫描）。
  - 异步回调：`choose_restore`/`load_manifest` 的 `restored()` 重新取得守卫后再修改 extras/账号绑定并 rescan，异常/拒绝均释放且不修改。
  - 综合查漏结果：工作区内直接改 `self.ignored`/`self.extras`/清单设置/root 的入口已全部覆盖；`display_catalog` 仅在扫描 tail 内运行且受扫描 busy 保护，未加生成器不安全装饰器；`choose_restore`、`restore_missing`、`load_manifest`、`setup_project`、`add_external_*`、`remove_extra`、`save_*`、`open_folder`、`choose_root`、`invalidate`、`rescan` 均已核对；`ScheduledSyncDialog.choose_root` 未改动；未改变忽略/恢复/嵌套边界/清单父仓保护语义。
- `test_device_integration.py`：6 处未传隔离参数的 `Window` 构造（all-ignored、partial、blank、blank_window、extras、partial-window 场景）全部补唯一临时 `plan_path` 与 `scheduled_tick_ms=0`；新增 `test_all_window_constructions_use_temp_plan_and_disabled_timer` 静态核查本文件所有 `app.Window(...)` 调用均含 `plan_path=`、`scheduled_tick_ms=0` 且不含 `~/.reporelay`。
- 新增测试：
  - 核心 `test_scheduled_sync.ReviewRound2Tests.test_scope_validator_rejects_stale_workspace_snapshot_before_lease`：validator 失效时 tick 跳过、消费槽位、无 runner 调用、next 未来、generation 0，恢复后下一槽位正常执行。
  - 集成 `test_scheduled_integration.ScheduledEndToEndTests.test_ignore_rejected_during_scheduled_batch_and_next_round_skips`：A 阻塞时 ignore B/manage_ignored 均被拒且 `self.ignored`/QSettings/rows/repos/selected/scan_ready 不变、无 `ignored_projects` 调用；释放后当前批次按启动范围完成 A、B（B 安全快进）；空闲成功忽略 B 持久化，下一轮 B 跳过中文原因且 patch `inspect/fetch` 断言 B 零调用、HEAD/远端不变、A 正常处理；恢复显示后 B 下一轮正常推送。
  - 集成 `test_manage_ignored_guard_blocks_tick_run_now_and_releases_on_error`：`manage_ignored` 持有守卫（`_manual_guard_depth==1`、`_manual_flag`/`manual_reason` 含“恢复已忽略仓库”）时直接 tick 跳过中文“不排队”、`run_now` 拒绝；释放后下一槽位正常执行；管理异常、save 异常、rescan 异常均零残留守卫，后续忽略/定时正常。
  - 集成 `test_range_change_entrypoints_rejected_during_scheduled_lease`：活跃租约下逐一调用 ignore/manage/remove_extra/add_external_path/add_external_project/make_project/choose_catalog_file/reset_catalog_file/open_folder/choose_root/invalidate/rescan/load_manifest/choose_restore，全部中文拒绝、零内存/QSettings/UI 状态变化、无文件选择器/模态弹出、守卫归零；`folder.setText` 恢复旧文本且只提示一次；过期 snapshot 被 `_scheduled_scope_for`/`_scheduled_scope_valid` 拒绝；租约释放后正常忽略可用。
  - 既有测试仅最小适配：`test_scope_cross_root_unscanned_ignored_and_external_no_fallback` 在 `ignore_project` 后等待其自动重扫完成再 `add_external_path`（新忙检查会拒绝扫描中新增外部目录）；未删除/弱化断言。
- 验证命令与结果：
  - `~/.venvs/reporelay/bin/python -m py_compile *.py tools/scan_bench.py`：通过。
  - `git -c core.whitespace=cr-at-eol diff --check`：通过。
  - `QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v`（正常环境未设置 `GIT_CONFIG_COUNT`/`GIT_CONFIG_PARAMETERS`）：全量 **279 项，278 项通过、1 项跳过**（`test_windows_updater_script_replaces_files_and_cleans_stale_internal`，Windows 原地替换实测），耗时 **319.327 秒**，OK；无 QThread Destroyed 告警、无重复覆盖；覆盖 0.24.0 三项 P0、0.25.0 多设备/扫描性能/第一轮 8 条修复、0.26.0 定时同步及第 2/2 轮前 4 条与本轮第 5 条审查修复。
  - `tools/scan_bench.py` 临时 HOME 隔离复跑（代码未改，仅确认哨兵隔离保持）：退出码 0，30/100 仓冷热 12 行有效、每轮 Git 调用 3 次，真实 `~/.reporelay` 未创建、临时 HOME 无 `.reporelay`；中位数与 §12 记录持平或略优。
- 待确认/限制：真实 GitHub 网络/Windows 实机/大型仓库/真实睡眠唤醒待现场验证；忽略/恢复等模态持守卫期间到期槽位会被消费跳过，恢复后不自动补跑（按新 `next_run_at`）；QSettings/重扫异常仅保证守卫释放与后续可用，不承诺已写入设置回滚；未修改 `README.md`、`docs/开发状态.md`、`docs/开发记录.md`、`version.py`（保持 `0.26.0`）、`CONTEXT.md`（文档由后续 Copilot worker 收尾）；PR #13 审查评论修复前只读核查为 5 条（`5070813801`/`5072839085`/`5072923362`/`5073032196`/`5085137140`），无新增；未合并、未批准、未打 tag、未发布、未触发 Windows Release 工作流。


## 14. 第 2/2 轮返工 2/2：PR #13 新增两条 P2（run_now 作用域校验、运行期新到期槽位消费）与 `_folder_changed` 加固（2026-12-29）

### 14.1 基线、预审来源与结论

- 基线：`SYNTEC-20104411/reporelay-026-integration` head `1578738`（PR #13 base `main`，含第 5 条审查修复 `0fa38ce` 与文档交接；工作树干净）。
- 增量规格预审：环境无 `spawn_teammate`，按 AGENTS 第 5 节降级只读子智能体 `spec-reviewer`（Explore，未修改任何文件；未传模型覆盖参数，沿用父会话原模型配置）。预审范围：`AGENTS.md`/`CLAUDE.md` 第 5 节、`CONTEXT.md`、本规格 §3.1/§10–§13、`app.py` 调度 worker/`_scheduled_tick`/`_scheduled_tick_done`/`_folder_changed`/`closeEvent`/手动守卫、`scheduled_sync.py` `tick/_process_due/run_now/scope_validator/_consume_skip_locked`、相关测试。
- 审查结论与处理决定：
  1. **run_now 预留前校验（采纳）**：新增 `_plan_config_key(plan)`（`root`/`repos`/`branch`/`remote`/`target_branch`/`auto_snapshot`/`schedule_kind`/`interval_minutes`/`daily_time`，不含运行时/状态字段）与 `ScheduledSyncEngine._scope_valid()`（`scope_validator` 为 `None` 为真、异常按 `False`）。`run_now` 第二次 `with self._lock` 内、完成 stopped/plan/paused/active/manual busy 检查后，依次比对最新 plan 配置与 `snapshot` 配置、调用 `_scope_valid()`；不一致/失效返回 `RunOutcome(plan_id, False, "计划配置在试跑准备期间已变化，未执行立即试跑；请重新试跑" / "工作区范围在试跑准备期间已变化，未执行立即试跑；请重新试跑")`，不写槽位/不增 generation/不改 next_run/last_* /不保存/不调用 runner、不设置 `_active`。`_process_due` 第二锁在 active/last_slot/manual 检查之后、`scope_error`/validator/预留之前增加同一配置快照比对，不一致返回 `None`（不消费槽位，下一 tick 按最新配置处理）；`scope_validator` 异常按 False。
  2. **运行期新到期槽位消费（采纳 skip-only 专用线程）**：保留执行单飞（引擎锁/active lease/`last_slot`/next_run 保证同一时刻最多一个执行者），新增 `ScheduledSyncEngine.tick(now=None, *, skip_busy_only=False, busy_plan_id="")`：skip 模式在引擎锁内按 due 排序只消费 `plan_id != owner` 且最新仍到期的启用/非暂停计划，调用 `_consume_skip_locked` 写 `last_slot`、`last_skip_at=now_ts`、中文“已有计划 {owner} 正在执行，本次定时同步已跳过，不排队”，并按 `next_ref=max(now_ts, 当前时钟)` 推进 `next_run_at` 到严格未来（`_consume_skip_locked` 新增可选 `next_ref`，不改变普通路径默认语义）；不执行任何计划、不调用 runner、不写执行结果/generation。`ScheduledTickWorker` 支持 `skip_busy_only`/`busy_plan_id`/`trigger_now`。`Window` 新增 `_scheduled_tick_workers` 集合与 `scheduled_busy_tick_worker`：已有 tick 线程运行且 `engine.active_lease()` 存在时，允许启动一个后台 skip-only 消费线程（带捕获的 owner 与触发时刻，即使执行租约在消费线程运行前释放也仍按该 owner 消费新到期槽位，不变成执行者）；`scheduled_tick_worker` 在任一 worker 未清理前保持非 None，仅全部清空后为 None；`_scheduled_tick_done` 在 finally 中清理集合/引用并归还剩余 worker、`wait/deleteLater`；`closeEvent` 对全部 tick worker（含集合/引用）拒绝关闭。`engine.tick()` 直接并发调用仍由引擎单飞；`run_now` 活跃租约时普通 tick 的 active 分支行为不变。
  3. **预审指出 pre-reservation 窗口**：主 tick 线程仍在作用域解析、尚未取得活动租约期间出现的新到期槽位不在 `active_lease` 分支内；本实现保持 `_scheduled_tick` 在该窗口不启动第二个执行者（避免优先级倒置），由正常 timer/后续 tick 处理；明确记录为已知残余边界（见 §14.5）。主任务复现场景（A 已持有执行租约阻塞）由 skip-only 线程准确消费 B。
  4. **`_folder_changed` 原子守卫加固（采纳）**：新增 `_restore_blocked_folder_change()`；`_folder_changed` 在 `_manual_guard_depth==0` 且存在 engine 时直接调用 `engine.begin_manual("应用正在执行手动操作（修改工作区范围）")`，失败（含异常）不更新 accepted 文本/不递增 epoch/depth、恢复旧 folder 文本（`blockSignals` 防递归）、记录中文并仅首次弹提示；成功后设置 depth=1/epoch++，在 `try/finally` 内更新 accepted 文本并调用嵌套 `invalidate()`，`finally` 调 `_end_manual_guard()` 释放。外层守卫路径保持嵌套语义；不改变扫描中 `invalidate` 的 `cancel_scan()` 行为，也不额外引入扫描/worker 拒绝以免改变既有测试行为。
  5. **规格与测试边界**：§5.2 构造签名以 §13/§14 补充 `scope_validator`；§10.3/§11 “重复 tick 不新建线程”修订为“不并发执行；运行期间允许新建只消费跳过槽位的检查线程”（见 §14.4 适配说明）；`_plan_config_key` 字段、拒绝原因、`skip_busy_only` 语义、worker 跟踪与 close/teardown 约定在此记录；文档最终收尾仍由 Copilot worker 负责。

### 14.2 两条 P2 修复前复现证据（head `1578738`）

1. **r5085808415 run_now 作用域/配置校验缺失**
   - 核心：`scope_validator=lambda: False` 时 `engine.run_now('rn')` 输出 `started=True`、`runner_calls=['rn']`（`REPRO6 core run_now validator false: started= True reason= 定时同步执行异常：执行器返回值不是 ScheduledBatchResult runner_calls= ['rn']`），执行器已被调用。
   - Window：`engine.scope_for` gate 返回旧 `WorkspaceScope` 后阻塞；期间 `ignore_project(b)` 成功并等待重扫完成（`b_ignored=True`）；释放 gate 后立即试跑仍以旧范围执行，A/B 远端均更新为本地领先提交（`REPRO6 after gate: a_remote_ahead=8f2121db expected_a=8f2121db b_remote=df3741d7 expected_b=df3741d7`），日志 `一键同步（立即试跑） · 成功 2 个`。
   - Window invalidate：gate 期间 `invalidate()` 后 `root=None`，释放后仍推送旧工作区仓库（`REPRO6 invalidate during gate: root= None ... after: remote= df585e6b expected df585e6b`，日志 `一键同步（立即试跑） · 成功 1 个`）。
2. **r5085808422 后台批次期间丢弃新到期槽位**
   - Window 计划 `plan-a` interval 1（due 1060）、`plan-b` interval 2（due 1120），A runner 阻塞并将假时钟推进到 1180；A 执行期间 1120 调用 `_scheduled_tick()` 返回早退：`during A: B next_run= 1120 B last_skip= ''`；A 完成后 `after A: clock=1180 calls=[('plan-a',1060,1060)] B generation=0 B next=1120`；下一次 tick 在 1180 以旧槽位补跑 B：`calls=[('plan-a',1060,1060),('plan-b',1180,1180)] B generation=1`，验证“延迟执行/排队”缺陷。
3. **低风险 `_folder_changed` 竞态**：原实现先 `engine.is_busy()` 再调用被装饰 `invalidate()`；若 `engine.begin_manual` 在两者之间被租约抢占，`invalidate` 被拒但 folder 文本/accepted 已更新；已用 patch `begin_manual` 返回失败的测试固定该窗口并验证修复后恢复旧文本、epoch 不推进、无守卫泄漏。

### 14.3 修复实现与综合查漏

- `scheduled_sync.py`：
  - `_plan_config_key`、`_scope_valid()`、`_consume_skip_locked(..., next_ref=None)`、`tick(..., skip_busy_only=False, busy_plan_id="")` 跳过消费路径；
  - `_process_due` 配置快照比对与 validator 复用；`run_now` 第二锁在预留前完成配置快照比对 + validator 校验并返回中文未开始。
- `app.py`：
  - `ScheduledTickWorker` 支持 skip-only 参数；`_scheduled_tick` 在有 tick 线程运行且持有活动租约时启动后台 skip-only 线程（捕获 owner/触发时刻），`_scheduled_tick_workers`/`scheduled_busy_tick_worker`/`scheduled_tick_worker` 维护；`_scheduled_tick_done` finally 清理；`closeEvent` 拒绝存在任意 tick worker 时关闭；
  - `_folder_changed`/`_restore_blocked_folder_change` 原子守卫加固；`Window` 初始化新增 worker 集合/并发引用；
  - 既有 `_scheduled_scope_valid`/`_workspace_epoch`/手动守卫/范围变更互斥与第 5 条修复协同，无新接口破坏。
- 新增测试：
  - 核心 `test_run_now_validates_scope_and_plan_config_before_lease`：validator False/抛异常/scope_for 回调翻转 validator/scope_for 回调 `set_auto_snapshot` 配置变化均 `started=False` 中文原因、runner 零调用、store 零额外保存、plan 全字段不变、无 busy；正常 validator True 时 run_now 正常执行。
  - 核心 `test_process_due_config_snapshot_mismatch_leaves_slot_for_latest_config`：`set_auto_snapshot` 在 scope 解析期间改变配置（保持 next_run/generation）时 tick 无 outcome、无 runner、槽位未消费；下一 tick 使用新配置正常执行。
  - 核心 `test_skip_busy_only_consumes_due_slots_without_executing`：skip-only 在 `busy_plan_id="plan-a"` 时仅消费 plan-b（日/间隔 due，排除 owner 与 paused），中文原因/next 1240/generation 0/runner 零调用；重复 skip-only 无重复消费。
  - 集成 `test_run_now_rejects_stale_scope_after_gate_changes`：真实 Window 在 `scope_for` 返回旧作用域后 gate，期间分别 `ignore_project(b)` 并等待重扫、`invalidate()`、`set_auto_snapshot` 变化配置，释放后立即试跑均中文“立即试跑未开始”且原因含“工作区范围/计划配置”，无批次/无 Git/远端不变/plan 字段不变/无 busy；`ignore` 场景 B 保持 ignored 且持久化。
  - 集成 `test_background_batch_consumes_new_due_plan_slot`：真实 Window 计划 A/B 不同间隔、A runner 阻塞并推进假时钟 1180；1120 调用 `_scheduled_tick()` 后后台 skip-only 将 B 记为 skipped（`已有计划 plan-a 正在执行`/`不排队`、`last_slot=plan-b@1120`、`last_skip_at=1120`、`next_run_at=1240`、generation 0、`last_trigger=""`、B 零 runner 调用），混合 paused 保持；重复触发不重复消费；释放 A 后 A 正常完成，1180 再 tick 不执行 B，禁用 A 后 1240 的下一槽位 B 正常执行 generation 1；结束后 worker 集合/引用全部清理。
  - 集成 `test_folder_changed_atomic_guard_race_and_exception_release`：patch `engine.begin_manual` 返回忙失败时 folder 文本/accepted/epoch/root/rows/repos 不变、守卫不泄漏、仅一次“暂不能修改工作目录”提示；正常路径守卫内更新并 invalidate；`invalidate` 抛异常时 finally 释放守卫且后续 folder 变更/重扫可用。
  - 既有测试适配：`test_background_tick_mapping...` 中“重复触发不新建线程”断言改为“不并发执行、不重复 runner 调用且仍有活动 worker”（引擎单飞/worker 集合维护语义）；`BaseCase.tearDown`/`wait_tick` 扩展等待 `_scheduled_tick_workers` 全部清理；其余断言未弱化。
- 综合查漏：PR #13 评论修复前/提交前核查为 7 条（`5070813801`/`5072839085`/`5072923362`/`5073032196`/`5085137140`/`5085808415`/`5085808422`），无新增；`run_now`、`tick`、`skip_busy_only`、manual guard、scope_validator/epoch、other due plans、Dsh/设备/范围入口、worker 清理与关闭路径均已复核；未修改 `README.md`、`docs/开发状态.md`、`docs/开发记录.md`、`version.py`（保持 0.26.0）、`CONTEXT.md`。
- 验证命令与结果：
  - `~/.venvs/reporelay/bin/python -m py_compile *.py tools/scan_bench.py`：通过。
  - `git -c core.whitespace=cr-at-eol diff --check`：通过。
  - `QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v`（正常环境未设置 `GIT_CONFIG_COUNT`/`GIT_CONFIG_PARAMETERS`）：全量 **285 项，284 项通过、1 项跳过**（`test_windows_updater_script_replaces_files_and_cleans_stale_internal`，Windows 原地替换实测），耗时 **334.789 秒**，OK；无 QThread Destroyed 告警、无重复覆盖；覆盖 0.24.0 三项 P0、0.25.0 多设备/扫描性能/第一轮 8 条修复、0.26.0 定时同步及 PR #13 前 5 条 + 本次 2 条审查修复。
  - `HOME=$(mktemp -d) QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python tools/scan_bench.py`：退出码 0，30/100 仓冷热 12 行有效、每轮 Git 调用 3 次；真实 `~/.reporelay` 未创建、临时 HOME 无 `.reporelay`；哨兵隔离（临时 plan_path/scheduled_tick_ms=0）保持。
- 待确认/限制：
  - 真实 GitHub 网络（SSH/gh 授权、私有远端）、Windows 实机、大型仓库、真实睡眠/唤醒待现场验证；
  - skip-only 消费在后台执行租约期间对 `next_run_at` 使用 `max(触发时刻, 当前时钟)` 计算以保证严格未来；主 tick 尚处于作用域解析且未取得租约的极窄 pre-reservation 窗口仍等待下一次定时器/正常 tick（不启动第二个执行者）；
  - QSettings/重扫异常仅保证守卫释放与后续可用；worker 关闭/teardown 已覆盖集合清理，直接销毁对话框等外部边界仍受既有 Qt 生命周期限制；
  - 文档最终收尾由后续 Copilot worker 完成；未合并、未批准、未打 tag、未发布、未触发 Windows Release 工作流。
