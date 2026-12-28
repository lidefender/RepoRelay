# RepoRelay 0.25.0 · 大量仓库扫描（2026-12-27）

## M 级代码前预审
环境无 spawn_teammate，降级只读子智能体 spec-reviewer（spec_reviewer）。已审 AGENTS/CLAUDE、README、CONTEXT、开发状态和最近记录、本目录 spec、performance、sync-ignore、batch-results、retry-failures、committed-large-files 与 app/relay 及对应测试。无未决冲突。按本次指令仅测临时本地样本，覆盖旧规格的真实目录基准和默认发版要求，版本文件和项目文档由协调者管理。

采纳分代隔离、取消后等待释放再替换、分批显示及清单统计抑制。每轮重走边界与清单，普通仓仅复用已验证输入的成功结果，工作区变化、工作树、忽略、换根、强制刷新等对照全量；特殊根、复杂配置和异常保守复查。扫描不联网，预览执行实时检查不读缓存。以离屏闸门、并发上限、增量等价及全量 unittest 验收。

## 计时
macOS 26.3 arm64，Python 3.10.20，Git 2.50.1，PySide6 6.10.3。在项目根运行 QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python scan_bench.py。不设置 Git 配置覆盖。仅临时目录，GitHub 地址只作清单字符串。每规模三组新窗口与同窗口无变更重扫，冷指无应用扫描缓存，含构造和 show，不清 OS 缓存。首行以 processEvents 返回且有仓库行计，结束含 worker 清空及再处理一次事件。循环休眠 1 ms，记录含启动的最大采样间隔。原始列为仓数、轮次、冷热、首行 ms、完成 ms、最大间隔 ms、Git 子进程数。断言失败则该轮无效，检查样本及扫描日志后重测。

样本以已提交 main 副本构造，含 code 根、repo1/child、每五个中一个使用本地 bare 其余为离线清单地址、每三仓一脏、每十仓一领先、忽略 repo7、普通目录与关联工作树各一。

### 01f67a1 基线
```
30 1 cold 381.4 473.9 239.7 3
30 1 hot 91.5 141.7 26.8 3
30 2 cold 55.8 107.5 25.9 3
30 2 hot 58.6 104.4 23.2 3
30 3 cold 60.3 100.9 21.7 3
30 3 hot 51.0 92.3 21.9 3
100 1 cold 58.3 240.7 73.7 3
100 1 hot 57.0 244.1 107.4 3
100 2 cold 99.4 282.8 106.3 3
100 2 hot 57.1 235.2 107.0 3
100 3 cold 61.9 239.2 107.0 3
100 3 hot 61.6 236.8 116.2 3
```

## 实现与验收边界

- 冷扫在根目录树首次发现未忽略仓库时先检查并发出该行，后续仓库不用等 code 根仓的目录分类。各代独享 Event 令牌、队列、边界、外部归属与缓存。UI 以约 6 ms 为每轮处理预算，空队列 2 ms 后再查。行和清单分片，核对完再统一统计。扫描时可滚动、选中、勾选和取消，写操作及凭证修改等待核对结束。
- 仅只读扫描允许父子并行，检查最多 min(4, LOCAL_WORKERS) 路；根目录和附加目录发现、清单核对分别最多 LOCAL_WORKERS（本机 16）路，分阶段运行。批处理只派发可立即运行的任务。同步、预览和推拉使用既有并发参数与父子顺序。
- “重新扫描”在同根、同外部目录、同忽略集及同清单路径下复用成功的普通 Repo。每次重走目录树，按仓汇总路径、类型、inode、大小、mtime/ctime、嵌套边界，读取失败保守失效。每轮仍验证路径、关联工作树、Git 操作标记、.git 身份、HEAD、当前引用（含 packed-refs）、配置内容和 index 属性；命中跳过配置解析和 Repo 构造。异常、复杂配置和全局重写回退原检查。工作区摘要只参与刷新失效，Repo 本身不含 dirty，不能由摘要推断干净；产物目录仍按 scan 原有规则跳过。清单每次加载、按原函数补录，已确认的本地 origin 直接与清单核对，其他条目分组 assess。code 目录分类每次重算。菜单“仓库 → 全量重新扫描”忽略上轮缓存。
- 取消停止后续派发，丢弃排队行和未发布缓存，清空半成品列表。替换请求等待上一代后台退出再启动，不叠加线程池。已在运行的文件系统调用、Git 子进程、清单核对小批次或已开始的原子登记会自然完成，取消不回滚已经写入的清单。扫描不主动 fetch，后台更新独立；同步、预览、执行、重试、大文件检查和规则同步均不传扫描缓存。
- test_scan_performance.py 使用临时 bare 和克隆，对照增量与强制复扫，检查文件、提交、分支、引用、锁、远端、增删移动、嵌套、忽略、工作树、切根、清单冲突、实时 inspect/fetch。闸门测试覆盖取消重扫、代次、首行、心跳与两路上限，模拟实际 updater.check_update 阻塞超时。原有测试未改。

### 优化后
```
30 1 cold 251.4 287.2 242.0 3
30 1 hot 25.4 59.4 10.4 3
30 2 cold 10.9 65.8 11.9 3
30 2 hot 27.7 62.4 10.4 3
30 3 cold 18.7 69.5 18.7 3
30 3 hot 26.9 60.7 9.9 3
100 1 cold 15.6 198.2 17.0 3
100 1 hot 34.1 190.1 17.5 3
100 2 cold 16.9 191.4 18.5 3
100 2 hot 34.7 198.7 17.1 3
100 3 cold 19.3 201.8 16.7 3
100 3 hot 39.5 197.4 18.7 3
```

三次中位数，单位 ms，括号为耗时下降比例。每轮 Git 调用均为 3 次（基线与优化后相同）。

|仓数与操作|首行|完成|单轮最大事件间隔|
|---|---|---|---|
|30 冷|60.3 → 18.7 (69.0%)|107.5 → 69.5 (35.3%)|25.9 → 18.7 (27.8%)|
|30 热|58.6 → 26.9 (54.1%)|104.4 → 60.7 (41.9%)|23.2 → 10.4 (55.2%)|
|100 冷|61.9 → 16.9 (72.7%)|240.7 → 198.2 (17.7%)|106.3 → 17.0 (84.0%)|
|100 热|57.1 → 34.7 (39.2%)|236.8 → 197.4 (16.6%)|107.4 → 17.5 (83.7%)|

首个 30 仓窗口含 Qt 字体初始化等一次性开销，保留原值。冷扫首行可提前显示，热扫先收齐目录摘要。100 仓热刷新仍需走目录及重建表格，单轮成本接近优化后冷扫；相对基线的变化包含调度和 UI 改动，不能全部归因于缓存。小文件样本不代表大型源码树，逐文件 lstat 在慢盘可能较贵。Windows、真实网络和大型工作区待实机验证。

2026-12-27 验收：~/.venvs/reporelay/bin/python -m py_compile *.py 与 git -c core.whitespace=cr-at-eol diff --check 通过。QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v 共 170 项，169 通过、1 跳过 Windows 原地替换脚本实测，155.543 s。未新增 Git 配置覆盖。未构建、未发版。

## 0.26.0 收尾复验 · scan_bench.py 隔离修复（2026-12-28）

- 预审自查（S 级小修，未派子智能体）：核对 `scan_bench.py`、`test_scan_performance.py`、`app.Window` 注入接口与 `.scratch/reporelay-sync/scheduled-sync.md` §10；范围为基准脚本计划路径/定时器隔离与对应离屏测试，不改同步逻辑、接口、依赖或用户真实数据，无冲突。
- 修复：`scan_bench.py` 中唯一 `app.Window(...)` 构造（`measure()`，覆盖 `size` 30/100 与轮次 1–3 的冷启动循环）全部改为 `plan_path=root.parent / f"scheduled-sync-{size}-{n}.json"`（位于每组基准的临时目录）并设置 `scheduled_tick_ms=0`；不再使用 `scheduled.default_plan_path()` 或默认 30 秒定时器，不读取/写入用户真实计划，不触发启动恢复写回、定时 `tick` 或任何同步/网络计划。
- 新增测试：`test_scan_performance.ScanPerformance.test_scan_bench_isolated_plan_timer_and_no_sync`。使用 `scan_bench.fixture(..., 30)` 与临时 `HOME` 哨兵计划文件（内容含哨兵且 mtime/size 记录），包装 `app.Window` 记录全部构造参数，包装 `scheduled.PlanFileStore` 记录实际路径，patch `scheduled.default_plan_path` 返回哨兵（断言未被调用），patch `scheduled.execute_plan`、`ScheduledSyncEngine.tick/run_now`、`relay.publish/save_snapshot/fetch` 抛错；连续运行 `measure(..., 1)`、`measure(..., 2)` 验证每次构造均传临时绝对 `plan_path`、`scheduled_tick_ms=0`、`scheduled_tick_timer is None`、无计划/加载错误、存储路径位于临时目录且不存在、哨兵文件内容/大小/时间未变。测试耗时约 1.2 秒。
- 隔离基准复跑：`HOME=$(临时目录) QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python scan_bench.py`（运行后删除临时 HOME）。外部检查真实 `~/.reporelay` 不存在（运行前后哨兵真实默认计划路径均不存在），临时 HOME 下未生成 `.reporelay/scheduled-sync*.json`，脚本退出码 0、每轮 Git 子进程均为 3 次。
  - 首次复跑（临时 HOME，冷启动/文件系统噪声较大）：30 仓冷/热完成中位数约 68.6/63.5 ms（首行 12.2/27.0 ms），100 仓冷完成 338.7/291.1/207.2 ms、热完成 203.6/220.8/188.4 ms；脚本断言全通过，未出现定时同步/计划文件访问。
  - 稳定复跑原始输出（临时 HOME；列：仓数、轮次、冷热、首行 ms、完成 ms、单轮最大间隔 ms、Git 调用数）：
```
30 1 cold 221.2 263.5 210.1 3
30 1 hot 27.3 62.3 10.7 3
30 2 cold 12.5 67.7 12.5 3
30 2 hot 23.1 63.0 12.8 3
30 3 cold 12.1 68.6 12.1 3
30 3 hot 69.3 106.7 41.2 3
100 1 cold 17.6 181.7 17.3 3
100 1 hot 31.2 182.5 17.2 3
100 2 cold 20.5 196.0 17.7 3
100 2 hot 33.9 183.4 15.1 3
100 3 cold 19.0 189.5 19.0 3
100 3 hot 42.5 211.0 15.6 3
```
  - 三次中位数（稳定复跑）：30 冷首行/完成/最大间隔 12.5/68.6/12.5 ms，30 热 27.3/63.0/12.8 ms，100 冷 19.0/189.5/17.7 ms，100 热 33.9/183.4/15.6 ms；相对 0.25.0 记录的中位数（30 冷 18.7/69.5/18.7，30 热 26.9/60.7/10.4，100 冷 16.9/198.2/17.0，100 热 34.7/197.4/17.5）整体持平，30 热/100 冷首行及最大间隔存在正常波动，未见可归因于本次隔离修复的性能退化。样本仍为 macOS 离屏小文件临时目录，不代表大型源码树或 Windows 实机。
- 验证：`~/.venvs/reporelay/bin/python -m py_compile *.py` 与 `git -c core.whitespace=cr-at-eol diff --check` 通过；`QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v` 全量 238 项，237 通过、1 项跳过（Windows 原地替换实测），耗时 252.304 秒，OK。未改 `README.md`、`docs/开发状态.md`、`docs/开发记录.md`、`version.py`、`CONTEXT.md`、`committed-large-files.md`；未构建、未发版、未打 tag、未触发工作流。
