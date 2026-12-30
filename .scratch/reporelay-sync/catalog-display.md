# RepoRelay · 目录显示区与主窗口垂直排版优化规格

2026-12-30 · 目标项目版本 0.26.0（界面布局修复，用户任务明确要求不改 `version.py`、不发布、不打 tag） · 基线 main `7712d7d` · 关联规格：[spec.md](spec.md)、[row-actions.md](row-actions.md)、[context-menu.md](context-menu.md)、[root-directories.md](root-directories.md)

## 1. 目标

修复用户反馈“目录显示栏太扁，只能显示一行”：在 1366×768（及高 DPI 等同逻辑尺寸）下主窗口表格只能看到 1 行目录。优化整窗垂直空间分配，让目录/仓库列表默认至少显示 5 行（1366×768、1920×1080），极小窗口（800×600 / 最小尺寸）至少显示 3 行；支持拖动分隔条调整目录显示区高度并记忆；长中文路径多行可读且可完整复制完整路径；保留主列表、操作按钮、结果中心与操作记录可用，不改同步/预览/推送/计划等业务逻辑。

本仓库当前只有一个“目录/仓库列表”控件（`Window.table`，第 1 列标题为“目录”，同时包含仓库行、非仓库目录行和清单行），不存在独立于主列表之外的“目录列表”控件。本规格把该主表视为“目录显示区/目录列表”（也是“主仓库列表”），下方结果中心与操作记录通过垂直 `QSplitter` 与主表共享空间。行数据由 `result()`（仓库行）、`add_folder()`（非仓库目录行）和 `display_catalog()`（清单行）插入，`_row_target` 的三类行不变量保持不变。

## 2. 修改前复现（main `7712d7d`）

复现环境：macOS 源码离屏 Qt（`QT_QPA_PLATFORM=offscreen`，PySide6 6.10.3，Fusion + `app.CSS`），隔离临时 HOME、临时 QSettings(INI)、临时 Git 工作区（根仓库带 `lidefender/code` 远端 + 顶层子仓 2 个 + 嵌套子仓 1 个，共 4 个仓库行；6 个中文长目录名 + 1 个嵌套目录 `业务线` + 1 个 Git 忽略目录 `归档资料`，共 8 个非仓库目录行；总计 12 行）。

| 场景 | 逻辑窗口 | DPR/物理像素 | 主表几何 (x,y,w,h) | 视口高 | 行高 | 可见完整行 | 列0宽 | 顶部控件高 | 结果中心高 | 操作记录高 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1366×768 | 1366×768 | 1.0 / 1366×768 | (24,251,1318,102) | 46 | 38 | **1** | 352 | 203 | 202（树123） | 102 |
| 1920×1080 | 1920×1080 | 1.0 / 1920×1080 | (24,279,1872,314) | 258 | 38 | **6** | 629 | 231 | 271（树192） | 105 |
| 高 DPI 2x（1366×768 逻辑） | 1366×768 | 2.0 / 2732×1536 | (24,251,1318,102) | 46 | 38 | **1** | 352 | 203 | 202（树123） | 102 |

说明：1920×1080 修改前已有 6 行可见（基线如此），本次优化需保持 ≥5 行并改善整体空间；缺陷集中在 1366×768 及更小逻辑尺寸/高 DPI 逻辑尺寸（可见 1 行）。

复现证据（保存在 `evidence/catalog-layout/`，并复制到 `/tmp/reporelay-catalog-layout-evidence/` 便于汇报）：
- `before-1366x768.png` / `before-1366x768.json`
- `before-1920x1080.png` / `before-1920x1080.json`
- `before-highdpi-2x-1366x768.png` / `before-highdpi-2x-1366x768.json`

### 受挤压区域定位（`app.py` 修改前）

- `Window.__init__` 外层 `QVBoxLayout` 边距 `(24,20,24,20)`、间距 12；`controls` 内部 5 行间距同样 12，1366×768 下占 203px（1920 下 231px）。
- 主表 `self.table` 与 `details` 同为外层垂直布局子项，stretch 比例 3:1，但没有最小高度/可拖动分隔条；结果中心 `SyncResultCenter`（标题行 + 重试行 + 树最小高度 96、最大 230）无 stretch 且固定占 202px，导致 1366×768 下主表仅分到 102px，视口 46px < 2×38px 行高，只能显示 1 行。
- 主表 `setWordWrap(False)`、`verticalHeader().setDefaultSectionSize(38)`、行高固定 38px、列 0 为 Stretch（1366 下 352px），长中文路径单行截断；列 0 tooltip 仅外部目录行写完整路径。
- 无 QSplitter、无目录区高度持久化与旧布局迁移逻辑。表头/边框/CSS padding 合计约 56px（修改前主表高 102 - 视口 46），计算最小高度需使用实际 `table.height() - table.viewport().height()`，不能只算表头。
- 右键菜单“复制路径”复制完整本地路径，仅对 `Path` 行可用；清单项无可解析本地路径时禁用；无 Ctrl+C 复制。

## 3. 设计

### 3.1 整窗垂直空间分配（`app.py`）

1. 外层边距压缩为 `(14,6,14,6)`、间距 4；`controls` 间距 4；标题字号 26→24px；表头 section padding `9px`→`2px 8px`（实测表头约 28px）；CSS 增加覆盖规则 `QLineEdit {padding:4px 8px;}`、`QTableWidget {padding:4px;}`、`QTreeWidget {padding:0px;}`、`QTextEdit {padding:2px 6px;}`、`QTableWidget QComboBox {padding:2px 4px;}`、`QSplitter::handle {background:#d6dfe9;}`，`QPushButton` padding 改为 `4px 10px`、`primary_menu` 为 `4px 0`（`showEvent` 中按抛光后 sizeHint 对齐主/菜单按钮高度），保留全部按钮/输入/菜单文案，不裁切；`catalog_bar` 保留在控件区，显示时高度计入几何测试。实测 1366/1920 顶部控件高由 203/231 降至 165（含 `catalog_bar` 199），按钮区可见可用；主表 chrome 实测约 38px。
2. 新增垂直 `QSplitter`（`self.catalog_splitter`）：
   - 上区：`self.table`（目录/仓库显示区）；拖动后主表增大/缩小，下方结果中心与操作记录按最小高度 clamp。
   - 下区：`self.lower_panel`，包含 `SyncResultCenter`、`self.details`（操作记录，最小高度 24；配合 `QTextEdit {padding:2px 6px;}` 实测内层 viewport 高度 ≥ 字体行高，800×600 下至少可见一条完整日志；lower 最小高度 100 起步，实际取 `max(100, lower_layout.minimumSize().height())`，含结果时约 157）。
   - 说明区压缩：移除原独立长说明标签；原文保留在 `self.details.setToolTip(...)`（完整原文）与 `details` 占位提示前一行（"保存快照仅本地提交；一键同步整合远端并推送；一键拉取整合远端。" + 原“操作记录会显示在这里...”），不删除信息、不裁切文字。
   - `SyncResultCenter`：contentsMargins `(0,0,0,0)`、spacing 1；结果树最小高度不再固定 32，而由 `tree_required_height()` 动态计算：`表头高 + max(顶层结果行实际高度, 行内按钮高度+4, 字体行高) + 需要时的横向滚动条高度 + 树内边距/边框`（全部按实际字体/行高/DPI/QStyle 测量，不硬编码行高）；`minimum_required_height()` 再按 `heightForWidth` 计算标题摘要行与重试行（含“仅重试失败仓库”按钮）高度，加树最小高度得到结果中心最小高度；树最大高度取 `max(230, tree_min)`。
   - 结果树列宽随宽度自适应：`header.setStretchLastSection(False)`，宽度 <1000px 使用紧凑列宽（列0=140、列1=60、列2=72、列4=160、列5=84，列3 Stretch；800 宽下结果树无横向滚动且失败行/重试按钮行高稳定），宽度 ≥1000px 使用默认列宽（170/78/132/200/96，列3 Stretch）。`set_batch`/`_refresh_retry_state`/列宽切换通过 `on_layout_changed` 通知窗口重算布局。
   - `_update_catalog_minimums()` 先刷新结果中心最小高度并写入 `result_center.setMinimumHeight(...)`，再计算主表最小高度与下区最小高度；`_apply_catalog_layout()` 的结果中心最大高度为 `max(result_min, min(240, lower_height*0.6))`，保证结果树不会被 110px 固定上限压没；实测 800 结果场景结果中心/树 131/61（树头 28、viewport 31、首行 27）、操作记录 48；最坏超长路径 + `catalog_bar` + 结果时仍为 131/61 与记录 32，无横向滚动/按钮可用。
3. 最小高度/可见行计算（以真实行高计，每行下限 38px、上限 59px 封顶，避免超长路径把极小窗口压垮）：
   - `chrome = table.height() - table.viewport().height()`（布局完成后读取实际表头+边框+padding；实测约 38px，无几何时用 52 估算）；`rows_h(n) = chrome + sum(前 n 行实际行高，缺失行按 38，单行 clamp [38, 59])`；`min3 = rows_h(3)`，`target5 = rows_h(5)`。
   - `lower_min` 取 `lower_panel.minimumHeight()` 与 `lower_panel.layout().minimumSize().height()` 较大值（含结果中心最小高度、日志最小 24 与间距；实测无结果约 131、有结果约 157）。
   - `handle = max(6, splitter.handleWidth())`；`max_top = available - handle - lower_min`。
   - 默认上区高度：`half = round(available*0.50)`；若 `available >= 420` 且 `target5 <= max_top`，`top = min(max(half, target5), max_top)`；否则（小屏）`top = max(min3, min(half, max_top))`，避免极小窗口把全部空间给主表而挤扁下区；若 `max_top < min3`（极端超长行），按优先级“下区最小可用 > 至少 3 个基准行高 > 5 行”取 `max_top`，仍保证不塌成 1 行并允许滚动。
4. 窗口默认 1190×800；最小尺寸调整为 `800×600`（原 810×540；用户任务要求支持 800×600 或最小尺寸）。与 `row-actions.md` 0.18.0 的“810px 最小宽度”冲突按本规格更新为 800px 最小宽度，并在 800×600 下断言全部按钮/输入/菜单可见可点、不重叠（若实测第 3 行工具栏在 800px 被裁切，则退回最小宽度 810 并在 810×600 验收，同时记录）。
5. 窄窗口列宽适配：表格宽度 < 1000px 时使用紧凑固定列宽（列1=100、列2=130、列3=128、列5=108，列4 固定 96，列0 独占剩余 Stretch；实测 800 宽下列0=182、无横向滚动条、表头与行内按钮不裁切），避免 800px 宽下目录列被挤压成 4–5 行高、状态列也被 WordWrap 撑高；宽度 ≥1000px 恢复默认列宽（列1=120、列2=145、列3=185、列5=132，列0/列4 双 Stretch）。切换阈值只在跨阈值时应用，不覆盖用户在同一模式下的列宽调整。
6. 默认分配时机：窗口首次显示（`showEvent`）、`resizeEvent`（用户未保存/未拖动时重算）、扫描完成（行高重算后）与 `catalog_bar` 显隐后。计算仅在窗口可见且 splitter 高度 > 0 时执行；编程设置期间用标志避免递归保存。

### 3.2 拖动记忆、缩放/DPI clamp 与旧极小布局恢复

- 新增 QSettings 键 `catalog_layout_v1`（JSON）：`{"version": 1, "catalog_height": int, "row_height": int, "dpi_scale": float}`。
  - `catalog_height`：当前逻辑像素高度（>0 且 ≤10000）；`row_height`：保存时基准单行行高（`BASE_ROW_HEIGHT` 或实际默认节高，>0 且 ≤500）；`dpi_scale`：保存时 `devicePixelRatioF()`（>0）。
- 写入时机：`splitterMoved` 去抖 200ms 写一次；`closeEvent` 仅在最终 `event.accept()` 前同步写入并 `settings.sync()`（被 `event.ignore()` 早退的关闭/延迟关闭不写，等下一次真正关闭）。写入不触碰 root/key/ignored/extras/清单路径等其他设置。
- 恢复规则（重开/尺寸/DPI 变化）：
  1. 有有效 `catalog_layout_v1`：校验 version==1、`catalog_height`/`row_height` 为正整数且范围合法、`dpi_scale` 为正有限数；`ratio = current_base_row_height / saved_row_height`（同时传入当前 dpr 与保存 dpr，仅当未变化/差异用于兼容旧格式）；`candidate = round(catalog_height * ratio)`；clamp 到 `[rows_h(3), max_top]`；**已保存有效布局时不重算默认公式**（仅 clamp/换算），窗口在 1366↔1920 或 DPI 变化后保留用户高度但受当前行高与可用空间约束。
  2. 有效值换算/clamp 前若 `candidate < rows_h(3)`（含只能 1 行的旧高度、0/负数经处理）或明显异常（>10000、NaN/Inf、bool/非数值、缺字段）→ 判定旧极小/损坏布局，自动恢复默认目标 `_default_top_height(available, lower_min)`（≥5 行优先，小屏 ≥3 行）。不写入 0/负/异常。
  3. 旧版兼容键（新键缺失时读取）：`catalog_height`、`catalog_panel_height`、`catalog_view_height`（标量/数字字符串/单元素列表或 QSplitter 尺寸列表首项）以及旧 JSON 中仅有 `dpi_scale` 无 `row_height` 的格式。解析失败、bool、0/负/NaN/Inf、超出范围、或换算后不足 3 行（如只能 1 行的旧 saved height）→ 恢复默认目标；解析有效且 ≥3 行 → clamp 使用（旧 JSON 仅有 `dpi_scale` 时按 `current_dpr / saved_dpi_scale` 换算）。
  4. 无新键且无旧键 → 走默认分配；`resizeEvent` 重新按默认公式分配，直到用户拖动或保存有效布局。
  5. 所有除零/类型错误安全回退默认，不抛出；其他设置保留。
- 测试使用独立 QSettings(INI) 或清空 `catalog_layout_v1`，避免同文件前一窗口布局污染后续用例。

### 3.3 长中文路径多行显示与完整复制（`app.py`）

- 主表列 0 使用轻量自定义委托 `PathWrapDelegate(QStyledItemDelegate)`（仅作用于第 0 列，其他列保持单行省略 + tooltip，避免状态列/分支列一起换行抬高行高）：
  - `MAX_LINES = 2`（最坏连续超长中文路径加固）：`sizeHint` 使用当前列宽与 `style().subElementRect(QStyle.SE_ItemViewItemText, ...)`（自动扣除复选框/图标区）计算文本宽度；以 `QTextLayout` + `QTextOption.WrapAtWordBoundaryOrAnywhere` 统计自然行数，展示行数取 `min(自然行数, 2)`；高度 = `max(38, 展示行数 * QFontMetrics.lineSpacing() + 6)`（实测 2 行=40px，最坏行高不再超过 2 行）。`display_text(text, font, width)` 在自然行数 >2 时二分查找可放入最多 2 行的前缀并追加“…”省略号（保持合理省略），完整路径仍由 tooltip/右键/Ctrl+C 提供。
  - `paint`：先用 `QStyle.CE_ItemViewItem`（清空 text，保留 `HasCheckIndicator`/CheckState、选中/禁用/焦点/交替背景）绘制底色与复选框，再对省略后的展示文本以 `QTextLayout` 在文本区垂直居中绘制最多 2 行；支持 `ForegroundRole`、禁用态、选中态配色；不覆盖 `editorEvent`，复选框点击切换保持 Qt 默认行为。
  - 列 0 文本保持现有相对路径语义（`根仓库  /`、`业务线/...`、`外部 / ...`）。
  - 行高重算：`_relayout_catalog_rows()` 同步调用 `table.resizeRowsToContents()` 并对每行 `max(38, rowHeight)`；触发点为行插入后（仅在扫描/清单批次完成时，避免逐行 O(n²)）、`display_catalog` 追加清单行后、`invalidate()` 清空后、列 0 宽度变化（`sectionResized` 经 `QTimer.singleShot(0)`/短去抖合并）与窗口窄宽列宽切换后；测试调用 `processEvents()` 或直接调用同步方法。
- 所有目录/仓库/清单行第 0 列 tooltip 为完整绝对路径（可解析时）；不可解析的跨盘清单项保留原提示并说明无法复制完整路径。
- 完整复制：
  - 右键菜单项文本改为“复制完整路径”（替换原“复制路径”；同步更新 `test_app.py`、`context-menu.md`、`README.md` 相关文案；`worktree_ui.py` 的“复制路径”属工作树清理窗口，不在本次范围，不改）。剪贴板写入完整未省略的绝对路径（`str(Path)`），无省略号；仓库行、非仓库目录行、可解析路径的清单行（`catalog.Entry.target(root, overrides)` 得到路径）均可用；`Entry` 无本地路径（如跨盘 external 且无 relative）时保持禁用并保留提示。
  - 主表支持 Ctrl+C（macOS 同时兼容 Cmd+C）：通过安装在 `table`/viewport 的事件过滤器处理 `QEvent.KeyPress` 且 `key == C` 且 `ControlModifier`/`MetaModifier`，复制当前选中/当前行完整路径；焦点在 `folder`/`key` 输入框、`details`、对话框等非表格控件时不拦截其原生复制。`self.busy` 不影响 Ctrl+C 复制（右键菜单仍维持 `show_row_context_menu` 的 busy 早退）。
  - 保留 `copy_path_for(path)` 作为唯一写入入口（右键、Ctrl+C、菜单共用），日志写“已复制完整路径”。

### 3.4 明确不做

- 不改 `relay.py`、`scheduled_sync.py`、`device_status.py`、`updater.py`、`large_files.py` 等同步/业务逻辑；不改 `version.py`、发布工作流；不创建 tag/Release/PR/合并；不操作真实业务仓库或真实 `~/.reporelay`。
- 不新增独立目录列表控件（与现有单主表 UI 一致），不改变行类型/同步语义/结果中心业务字段。

## 4. 验收条件

1. **复现与前后证据**：改代码前已采集上表三组修改前截图与几何；修改后在相同隔离数据/目录/窗口尺寸/DPI 下采集 `after-1366x768.png`、`after-1920x1080.png`、`after-highdpi-2x-1366x768.png`（及 1.5x 可选）与 JSON，记录前后可见完整行数、表格/行高/列宽/结果中心/记录/按钮几何；证据脚本归位 `tools/catalog_layout_evidence.py`，`evidence/catalog-layout/` 只放 png/json。
2. **默认可见行（含最坏超长路径）**：1366×768 与 1920×1080 默认窗口下主表至少 5 个完整可见目录/仓库行；800×600 与最小尺寸下至少 3 个完整可见行；任何受支持尺寸下不得只显示 1 行；主列表滚动正常。最坏数据集（根仓库 + 2 个超长中文嵌套/子仓库 + 6 个连续超长中文目录，共 9 行、8 行为超长路径，窄列宽自然换行 3+ 行）同样满足 1366×768 ≥5、1920×1080 ≥5（实测 9 行全部可见）、800×600 ≥3、高 DPI 2x/1.5x 同逻辑尺寸 ≥5，且含 `catalog_bar` + 失败批次时 1366 ≥5、800 ≥3。“完整可见行”定义：`table.scrollToTop()` 并完成布局事件后，对每行取 `table.visualItemRect(table.item(r,0))`，满足 `rect.top() >= 0` 且 `rect.bottom() < table.viewport().height()` 的行数（行高可变时不使用视口高/行高估算）。
3. **空间分配与可用性（含结果树首行）**：结果中心（含“仅重试失败仓库”）、操作记录、顶部全部按钮/输入（选择目录、重新扫描、管理账号、选择私钥、已忽略、全选、清空、编辑规则、同步规则、保存当前快照、一键拉取、预览并推送、一键同步/菜单）在 800×600、1366×768、1920×1080 下可见、无重叠、可点击且未被挤出窗口；含 `catalog_bar` 显示、结果中心有失败批次与长摘要、重试按钮启用的场景下，1366×768 ≥5 行、800×600 ≥3 行。结果树在 800×600 必须保留“表头 + 需要时横向滚动条 + 至少一个完整结果行（按实际字体/行高/DPI/QStyle 测量，包含行内重试按钮高度）”的高度：首行完整可见，失败行可滚动完整显示且行内“重试”按钮可见可用/可点击，详情可展开，操作记录至少可见一条完整日志；`catalog_bar` 与最坏超长路径同时存在时仍满足。不删除必要操作。
4. **拖动与记忆**：垂直分隔条可用鼠标（QTest 拖 handle 或等价事件）与 `setSizes` 调整；调高目录区后主表高度增大，下区仍 ≥ 最小可用高度；关闭重开恢复保存高度；调低同样记忆；DPI/窗口尺寸变化后按行高比例换算并 clamp，不超出可用空间、不导致主列表/按钮不可用。
5. **旧极小布局自动恢复**：预置 `catalog_layout_v1` 为 0、负数、bool、`"NaN"`、损坏 JSON、超大值、缺字段、`row_height=0`、只能 1 行的旧高度；旧键 `catalog_height=1/0/-5/"bad"/[1, 100]`、旧 DPI 比例 JSON；打开窗口自动恢复到默认目标（≥5 行优先，小屏 ≥3 行），不出现 1 行；其他设置（root/key/ignored/extras/清单路径等）不丢。
6. **多行路径与完整复制**：长中文路径展示最多 2 行（行高 ≥2 倍 `fontMetrics().lineSpacing()` 且 ≤2×lineSpacing+8；自然换行超过 2 行时第 2 行末尾合理省略“…”），列宽变化后行高重算且保持最多 2 行；tooltip 为完整绝对路径；右键“复制完整路径”与 Ctrl+C 对仓库行、非仓库目录行、可解析清单行复制内容与完整路径字节/Unicode 一致、无省略号；多个目录项（含最坏超长路径）均可复制；输入框/操作记录焦点下 Ctrl+C 不拦截；复选框仍可切换并触发 `itemChanged→count`，行内按钮仍可点击。
7. **回归**：`~/.venvs/reporelay/bin/python -m py_compile *.py tools/scan_bench.py tools/catalog_layout_evidence.py`、`git -c core.whitespace=cr-at-eol diff --check`、`QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v` 全量通过（基线 288 项，新增布局/持久化/路径测试；macOS 预期 287+ 通过、1 项 Windows 专用跳过）；无 QThread 告警、无断言弱化；0.24/0.25/0.26 回归通过；不改同步逻辑/版本/工作流。
8. **文档**：新增本规格；在 `docs/开发记录.md` 追加简短经验记录；`README.md` 的“复制路径”相关文案与规格索引、`context-menu.md` 菜单文案、`docs/开发状态.md` 同步更新（任务安排 Copilot worker 最终收尾，开发提交至少更新 README/context-menu 与开发记录）；证据目录稳定保存；不创建 PR/tag/Release/工作流。

## 5. 验证入口

- 新增 `test_app.py`（沿用根目录平铺约定）用例：
  - 离屏布局几何：1366×768 / 1920×1080 ≥5 完整可见行；800×600 或最小尺寸 ≥3 行；`catalog_bar` 显示 + 失败批次长摘要下仍达标；结果树首行完整可见、视口高度不小于顶层结果行最大高度、失败行重试按钮在树视口内可点击、详情可展开、操作记录可见完整一行；按钮可见/在窗口内。
  - 拖动/持久化/重开：`setSizes` + `splitterMoved`、QTest 拖 handle、关闭重开恢复；DPI/尺寸变化换算与 clamp；不同 INI 隔离。
  - 旧极小布局迁移：0、负数、bool、NaN、损坏 JSON、超大值、缺字段、`row_height=0`、1 行旧高度、旧键/旧比例自动恢复默认；其他设置保留。
  - 多行路径与完整复制：长中文路径行高/换行；列宽变化重算；右键菜单与 Ctrl+C 复制完整路径；输入框焦点不拦截；tooltip；清单行可解析路径复制；复选框/行内按钮回归。
  - 既有右键菜单/行/按钮/同步流程测试保留，更新“复制路径”→“复制完整路径”断言。
- 证据脚本：`tools/catalog_layout_evidence.py`（生成 before/after 截图与几何 JSON；`--with-results` 注入真实失败结果批次并记录 `result_tree` 的表头/视口/滚动条/列宽/首行/重试按钮几何）；证据目录 `evidence/catalog-layout/`。

## 6. 风险与待验证

- macOS 离屏字体与 Windows 实际字体不同，行高与可见行数在 Windows 实机待现场验证；800px 最小宽度工具栏需在离屏实测不裁切（失败则按 §3.1.4 记 810）。
- 极端超长路径（3+ 行）按最多 2 行省略展示，最坏连续超长路径已由 §8.5 兜底；结果树首行高度按实际字体/DPI 动态预留，最坏组合见 §8.6。
- 列 0 换行委托需回归复选框切换、行内按钮与行选择；Qt 版本差异（PySide6 6.10.3 离屏实测）。
- 无可解析本地路径的跨盘清单项无法复制完整本地路径（保持禁用并提示）。
- 未修改版本/工作流/同步逻辑；PR 创建、Windows 非发布 CI 与 DSH 盲验由协调者后续负责。

## 7. 规格预审记录

- 预审时间：2026-12-30，代码修改前。
- 审查者：环境无 `spawn_teammate`，按既有记录降级派发只读子智能体（Explore/spec-reviewer，沿用当前会话模型配置，未切换模型）。
- 预审材料：CLAUDE.md、README.md、CONTEXT.md、docs/开发状态.md、docs/开发记录.md 最近记录、spec.md、root-directories.md、row-actions.md、context-menu.md、本规格、app.py 相关实现、test_app.py、catalog.py。
- 审查结论：总体方向可行（复现几何准确、主表兼作目录区与真实 UI 一致），返回 9 条必须修改项与若干建议；均已处理：
  1. 800×600 与 `catalog_bar`/换行行高可行性 → 改用实际 chrome + 基准行高 38 计算，移除独立长说明标签、显式 lower_min、窄宽紧凑列宽、优先级兜底，并增加 catalog_bar/失败批次几何测试。
  2. 保存布局与默认重算冲突 → 明确有效保存值只换算+clamp、不重算默认；无保存/失效才走默认，且 `resizeEvent` 仅在未拖动/无有效保存时重算。
  3. 前 3/5 行实际行高不可控 → 基准行高 38；验收区分标准数据集与超长路径兜底；委托行高公式给定（lineSpacing+8，min 38）。
  4. 复制完整路径文案冲突 → 统一改“复制完整路径”，更新 test_app/context-menu/README；`worktree_ui` 明确不动；补充文档清单。
  5. 最小尺寸 810 vs 800 → 采用 800×600 并在本规格记录对 row-actions 0.18.0 的覆盖及 800px 工具栏实测兜底。
  6. 全部文案 vs 精简说明 → 原文保留到 details tooltip/占位，移除独立重复长标签。
  7. 旧键迁移与字段校验 → 明确 legacy 键清单、完整类型/范围校验、除零回退、DPI 兼容、去抖保存、仅最终关闭写入、`settings.sync()`、测试 INI 隔离。
  8. lower_min/换行标签 → 显式最小高度 + 宽度 800 长摘要实测；公式扣分隔条宽度。
  9. 可见行测量/重算时机 → 定义 `visualItemRect` 完整可见算法、同步 `_relayout_catalog_rows()` 与事件循环触发点、扫描/清单完成重算、无行默认行高。
  10. 其他建议采纳：基线 1920×1080 已有 6 行说明、before JSON 描述修正、脚本归位 `tools/`、保留 tree max 230、QSS 拆分避免连带改 QTextEdit/QTreeWidget padding、委托保留复选框/选中/禁用并可点。
- 冲突处理决定：`row-actions.md` 的最小宽度基线按本规格更新；`context-menu.md` 复制路径文案按本规格更新；`README.md` 相关表述与索引同步；`worktree_ui.py` 复制菜单不改；`version.py`/工作流按用户任务保持 0.26.0 不发布。
- 验证入口：`test_app.py` 新增用例 + 全量离屏 unittest + `tools/catalog_layout_evidence.py` 证据渲染 + `py_compile`/`diff --check`。

## 8. 实现与验证结果（2026-12-30）

### 8.1 前后对比（同一隔离数据/窗口/DPI；证据见 `evidence/catalog-layout/` 与 `/tmp/reporelay-catalog-layout-evidence/`）

数据：根仓库（`lidefender/code` 远端）+ 顶层子仓 2 个 + 长嵌套子仓 1 个 + 6 个中文长目录 + `业务线` + Git 忽略目录 `归档资料`，共 12 行（含长嵌套中文路径行 `业务线/门店库存盘点系统-华东区域-2026年度升级迁移项目`）。

| 场景 | 版本 | 逻辑窗口 / DPR / 物理像素 | 主表高 | 视口高 | 可见完整行 | 长路径行高 | 列0宽 | 顶部控件高 | 结果中心/树 | 操作记录高 | 分割条尺寸 | 按钮可用 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1366×768 | 修改前 | 1366×768 / 1.0 / 1366×768 | 102 | 46 | **1** | 38 | 352 | 203 | 202 / 123 | 102 | 无 | 是 |
| 1366×768 | 修改后 | 1366×768 / 1.0 / 1366×768 | 272 | 234 | **6** | 40（2 行） | 364 | 165 | 159 / 104 | 104 | [272, 265] | 是 |
| 1920×1080 | 修改前 | 1920×1080 / 1.0 / 1920×1080 | 314 | 258 | **6** | 38 | 629 | 231 | 271 / 192 | 105 | 无 | 是 |
| 1920×1080 | 修改后 | 1920×1080 / 1.0 / 1920×1080 | 428 | 390 | **10** | 38 | 641 | 165 | 240 / 185 | 179 | [428, 421] | 是 |
| 800×600（最小） | 修改前 | 810×600（旧最小尺寸夹取）/ 1.0 / 810×600 | 102 | 46 | **1** | 38 | 74 | 119 | 118 / 96 | 102 | 无 | 是 |
| 800×600（最小） | 修改后 | 800×600 / 1.0 / 800×600 | 188 | 150 | **3** | 40（2 行省略） | 182 | 165 | 108 / 53 | 71 | [188, 181] | 是 |
| 高 DPI 2x（1366×768 逻辑） | 修改前 | 1366×768 / 2.0 / 2732×1536 | 102 | 46 | **1** | 38 | 352 | 203 | 202 / 123 | 102 | 无 | 是 |
| 高 DPI 2x（1366×768 逻辑） | 修改后 | 1366×768 / 2.0 / 2732×1536 | 272 | 234 | **6** | 40（2 行） | 364 | 165 | 159 / 104 | 104 | [272, 265] | 是 |
| 高 DPI 1.5x（1920×1080 逻辑） | 修改前 | 1920×1080 / 1.5 / 2880×1620 | 314 | 258 | **6** | 38 | 629 | 231 | 271 / 192 | 105 | 无 | 是 |
| 高 DPI 1.5x（1920×1080 逻辑） | 修改后 | 1920×1080 / 1.5 / 2880×1620 | 428 | 390 | **10** | 38 | 641 | 165 | 240 / 185 | 179 | [428, 421] | 是 |

- 最终证据文件：`before-{1366x768,1920x1080,800x600,highdpi-2x-1366x768,highdpi-1.5x-1920x1080}.{png,json}` 与同名 `after-*.{png,json}`（修改前由 `7712d7d` 归档副本运行同一 `tools/catalog_layout_evidence.py` 与同一数据集生成；修改后在当前分支生成）；另有 800×600 结果场景 `after-800x600-results.{png,json}` 与最坏路径 + `catalog_bar` 结果场景 `after-worstcase-800x600-results.{png,json}`（见 §8.6）。
- 默认窗口尺寸（`Window.resize(1190, 800)`）与 800×600 含 `catalog_bar` + 失败批次长摘要 + 重试按钮场景由 `test_app.CatalogLayout` 断言通过：1366×768 ≥5 行、800×600 ≥3 行、结果树首行完整可见/行内重试按钮可见可点/详情可展开、操作记录至少可见一行、顶部全部可见按钮不越界且高度不小于 sizeHint、无横向滚动条。

### 8.2 拖动、重开、缩放/DPI 与旧极小布局

- 离屏真实 `QTest` 拖动分隔条（1366×768 向下 60px）：尺寸 [272,265]→[332,205]，`catalog_layout_v1` 写入 `{"version":1,"catalog_height":332,"row_height":38,"dpi_scale":1.0}`；关闭重开在 1366×768 精确恢复 [332,205]（误差 ≤2px），其他设置（root/key/ignored 等）保留；窗口切到 1920×1080 保持保存高度 [332,517]，切到 800×600 按行高/可用空间 clamp 至 [238,131] 且下区不低于最小高度，切回 1366 恢复保存高度；调低后重开同样记忆。
- 实际跨进程验证（同一隔离 INI，1366×768 保存 `height=330`）：1x 重开 `[330,185]` 可见 7 完整行；`QT_SCALE_FACTOR=2` 重开 DPR=2.0 逻辑尺寸 1366×768 仍 `[330,185]` 可见 7 行；`QT_SCALE_FACTOR=1.5`、窗口 1920×1080 重开 `[330,497]` 可见 7 行；窗口 800×600 重开按可用空间 clamp 且 ≥3 可见行、下区不低于最小高度（该跨进程探测在最终版间距压缩前执行，最终版 clamp 逻辑与 `CatalogLayout` 测试一致）。
- 旧极小/异常布局（`catalog_layout_v1` 损坏 JSON、0、负数、bool、超大值、缺字段、`row_height=0`、1 行旧高度 60；旧键 `catalog_height` 为 `"1"/"-20"/"bad"/"[1, 100]"`；旧 DPI JSON `{"catalog_height":300,"dpi_scale":2.0}`）打开后均自动清除无效布局并回到默认（1366×768 ≥5 行），root/key 等设置保留；`row_height` 比例换算（150@19 → 约 300）与换算后过小回退默认也通过 `test_saved_layout_scales_with_row_height_and_dpi`。

### 8.3 多行路径、tooltip 与完整复制

- 列 0 自定义 `PathWrapDelegate`：最多展示 2 行（自然换行超过 2 行时第 2 行末尾加“…”省略）；1366×768 长嵌套中文路径行高 40（≥2×17 lineSpacing），800×600 长路径行高 40 两行省略、列宽缩到 140 后仍保持 40（最多 2 行），不再随路径变长无限增高；其它列保持单行省略 + tooltip，状态列不被一起撑高。
- 所有仓库/目录/可解析清单行第 0 列 tooltip 为完整绝对路径。
- 右键“复制完整路径”（仓库行、非仓库目录行、清单缺失行、长路径行）与 Ctrl+C 均写入完整未省略绝对路径（与 `str(Path)` 一致、无省略号）；跨盘无 relative 的 `Entry` 项保持禁用；焦点在 `key` 输入框时 Ctrl+C 走原生文本复制不被拦截；复选框点击仍切换并触发 `itemChanged→count`。
- 既有 `test_app.Desktop.test_row_context_menu_all_row_types` 已同步断言“复制完整路径”。

### 8.4 回归与限制

- `~/.venvs/reporelay/bin/python -m py_compile *.py tools/scan_bench.py tools/catalog_layout_evidence.py`、`git -c core.whitespace=cr-at-eol diff --check` 通过。
- 全量离屏 `QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v`（结果树首行加固后最终运行）：295 项（基线 288 + 新增 `CatalogLayout` 7 项）中 294 项通过、1 项 Windows 原地替换脚本实测跳过，430.391 秒，OK、无 QThread 告警（0.24/0.25/0.26 回归通过；此前偶发 `test_push_rejection_retries_and_same_device_conflict` 本次全量通过，单独 5 次/模块 23 项亦通过，与本 UI 改动无关；`tools/scan_bench.py` 未改动未复跑）。
- 残余限制：800×600 下 `catalog_bar` 显示且结果中心有失败批次时操作记录会压缩至最小可用高度（仍可滚动，主列表 ≥3 行、结果中心重试按钮可用）；超长路径按最多 2 行省略展示，完整内容通过 tooltip/复制获取，最坏场景已由 §8.5 覆盖（800×600 ≥3、1366×768 ≥5）；Windows 实机字体与真实 GUI 待现场验证；`worktree_ui.py` 的“复制路径”不在本次范围未改；`version.py` 保持 0.26.0、未改发布工作流/同步逻辑、未创建 PR/tag/Release/工作流。

### 8.5 最坏连续超长中文路径加固（2026-12-30 返工）

- 问题：首版 `PathWrapDelegate` 按自然行数自动增高（未封顶），极端连续 3+ 行路径（每行 59px 或更高）在 800×600 视口 142px 下只能完整显示 2 行；仅靠 `_default_catalog_top` 的最小行高计算在期望行高超过封顶 59px 时也无法兜底。
- 加固设计：`PathWrapDelegate.MAX_LINES = 2`，展示最多 2 行、超出自然行数时二分查找可容纳前缀并在末尾加省略号；`vertical_padding = 6`（实测 2 行行高 = 40px，单行保持 38px），行高不再随路径长度无限增长；完整路径仍由 tooltip、右键“复制完整路径”与 Ctrl+C 提供，不退回单行不可读。`_catalog_rows_height` 继续按实际行高（[38,59] clamp）计算默认 splitter 高度，2 行行高稳定落入预算。
- 最坏隔离数据集（`tools/catalog_layout_evidence.py --worst-case`）：根仓库（`lidefender/code`）+ 2 个超长中文仓库 + 6 个连续超长中文目录（自然换行 3+ 行），共 9 行、8 行连续超长路径；证据文件 `before-worstcase-*.{png,json}` 与 `after-worstcase-*.{png,json}`（修改前由 `7712d7d` 归档副本同一脚本生成，修改前原证据 `before-*.png` 保持未改）。
- 实测（逻辑窗口 / DPR / 物理像素；完整可见行 / 主表高 / 视口高 / 最大行高 / 结果中心+树 / 操作记录 / 分割条）：

| 场景 | 修改前可见行 | 修改后可见行 | 修改后主表/视口/最大行高 | 修改后结果中心/树/记录 | 修改后分割条 | 横向滚动 | 按钮 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1366×768（1x） | 1 | **5** | 272 / 234 / 40 | 159 / 104 / 104 | [272, 265] | 无 | 全部可见可用 |
| 1920×1080（1x） | 6 | **9**（9 行全部可见） | 428 / 390 / 40 | 240 / 185 / 179 | [428, 421] | 无 | 全部可见可用 |
| 800×600（最小） | 1（810×600） | **3** | 188 / 150 / 40 | 108 / 53 / 71 | [188, 181] | 无 | 全部可见可用 |
| 高 DPI 2x（1366×768 逻辑 / 2732×1536 物理） | 1 | **5** | 272 / 234 / 40 | 159 / 104 / 104 | [272, 265] | 无 | 全部可见可用 |
| 高 DPI 1.5x（1920×1080 逻辑 / 2880×1620 物理） | 6 | **9** | 428 / 390 / 40 | 240 / 185 / 179 | [428, 421] | 无 | 全部可见可用 |

- 测试：`test_app.CatalogLayout.test_worst_case_long_paths_keep_minimum_visible_rows` 使用同一最坏数据（6 个连续超长中文目录 + 2 个超长仓库，至少 4 个连续超长行）断言 1366×768 ≥5、1920×1080 ≥5、800×600 ≥3，含 `catalog_bar` + 失败批次时 1366 ≥5、800 ≥3，所有超长行列高在 `[2×lineSpacing, 2×lineSpacing+8]`、无横向滚动、按钮/重试可用；自然行数 >2 的展示文本以“…”省略、tooltip 完整路径、右键“复制完整路径”与 Ctrl+C 复制完整绝对路径一致。`test_multiline_chinese_paths_tooltip_and_full_copy` 同步更新为 2 行封顶断言并验证省略号。
- 残余限制：800×600 下 `catalog_bar` + 失败批次 + 最坏超长路径时操作记录高度被压缩至最小可用（仍可滚动），主列表仍保证 ≥3 完整行；Windows 实机字体差异与真实 GUI 待现场验证。

### 8.6 800×600 结果树首行与行内重试加固（PR #15 P2 审查 r5095787947，2026-12-30）

- 复现（修改前 e71c741 当前代码，800×600 离屏 Window 注入真实 4 条混合结果：成功/跳过/冲突/失败可重试/可展开详情）：结果树整体高 38px（最小 32），表头 36px，viewport **0px**，横向滚动条可见 18px（列宽合计 756 > 视口 740），纵向滚动条 6px；顶层行 visualItemRect 高度 20/20/20/27px，完整可见结果行 **0 条**（首行 rect.bottom=20 超出 viewport 0）；失败行（含行内“重试”）在 row 3 完全不可见/不可点击，详情不可展开；提交中原 `evidence/catalog-layout/after-800x600.json` 亦记录树高 53px、仅表头/滚动条。根因：结果树最小高度固定 32px、`result_center` 上限固定 `max(110, ...)`，且结果树默认列宽在 800px 下溢出（horiz scroll 占高度），布局只保证结果中心顶部按钮可见而未保证结果行可见。
- 修复设计：`SyncResultCenter.tree_required_height()` 按实际 `header.height()/sizeHint`、顶层结果行实际高度（`visualItemRect`/`sizeHintForIndex`/行内按钮 `sizeHint+4`/字体行高）、按需横向滚动条高度、树内边距/边框动态计算；`minimum_required_height()` 再用 `heightForWidth` 计算标题摘要与重试行高度并设置 `tree.setMinimumHeight` / 结果中心最小高度；`_update_catalog_minimums()` 将结果中心最小高度计入下区最小高度，`_apply_catalog_layout()` 将结果中心最大高度设为 `max(result_min, min(240, lower_height*0.6))` 不再压到 110 以下。结果树 `setStretchLastSection(False)`；宽度 <1000px 使用紧凑列宽（140/60/72/Stretch/160/84，800 宽下无横向滚动、行高稳定），≥1000px 恢复默认（170/78/132/Stretch/200/96）；批次/重试/列宽变化通过 `on_layout_changed` 重新布局。同步压缩表头 padding 至 2px 8px、`QTreeWidget` padding 0、`QTextEdit` padding 2px 6px、`details` 最小高度 24，保证 800×600 操作记录至少可见一行完整日志；拖动记忆/旧布局恢复/缩放重开/2 行路径省略与完整复制逻辑保持不变。
- 修改后证据（`evidence/catalog-layout/` 与 `/tmp/reporelay-catalog-layout-evidence/`；原 before 截图未改，after-* 均按新样式重生成）：
  - `after-800x600-results.{png,json}`（正常数据 + 真实 3 条失败结果）：目录可见完整行 3（主表 188/视口 150）；结果中心 131，结果树高 61、表头 28、viewport 31、无横向滚动（列宽 140/60/72/236/160/84）、首行高 27 完整可见（`rows_fully_visible=1`），首行“重试”按钮 rect [668, 0, 84, 27] 在 viewport 内可见可用（`inside_viewport=true`）；操作记录 48；主表无横向滚动、顶部按钮可用。
  - `after-worstcase-800x600-results.{png,json}`（最坏 6 连续超长路径 + `catalog_bar` + 真实 3 条失败结果）：目录可见完整行 3（主表 170/视口 132），结果中心 131、结果树 61/表头 28/viewport 31/首行 27 完整可见、首行重试按钮在 viewport 内可见可用，操作记录 32（≥一条完整日志），controls 199（含 catalog_bar），主表无横向滚动、按钮可用。
  - `after-800x600.json` 无结果场景结果树 53/表头 28/viewport 23（占位行 20 完整可见），操作记录 71；`after-worstcase-800x600.json` 目录 3 行、结果树 53/viewport 23、记录 71。
  - 其余尺寸复测：1366×768 正常 6 行/最坏 5 行（主表 272/视口 234，结果树 104/表头 28/viewport 74，记录 104）；1920×1080 正常 10 行/最坏 9 行（主表 428/视口 390，结果树 185，记录 179）；高 DPI 2x（1366×768 逻辑，物理 2732×1536）正常 6/最坏 5；1.5x（1920×1080 逻辑，物理 2880×1620）正常 10/最坏 9；所有场景无横向滚动、按钮可用。
- 测试：新增 `test_app.CatalogLayout.test_result_tree_first_row_and_retry_visible_at_800x600`（4 类混合结果 + 失败行滚动重试/button 点击回调/QTree 行选择/展开详情/操作记录视口≥行高/目录≥3），扩展 `test_default_layout_visible_rows_controls_and_catalog_bar`（`catalog_bar` 下 800 结果树首行与重试按钮、目录≥3）与 `test_worst_case_long_paths_keep_minimum_visible_rows`（最坏路径+`catalog_bar`+失败结果下结果树首行/重试/详情/操作记录/目录≥3）；共 7 项 `CatalogLayout` 测试通过；全量回归结果见 §8.4。
- 残余限制：结果树按“至少一个完整结果行（含行内重试按钮）”预留高度，展开后的详情行若较高/较长需滚动查看；800×600 下 `catalog_bar` + 最坏路径 + 结果同时存在时操作记录为最小可用高度 32（仍完整显示一行并可滚动）；Windows 实机字体/DPI 与真实 GUI 待现场验证。

### 8.7 Windows 非发布 CI 两项 CatalogLayout 失败兼容修复（run 52714948003，2026-12-30）

- CI 基线：PR #15 head `c7dc740`，`release.yml` + `publish_release=false` 非发布运行 `52714948003`：全量 295 项中 293 通过、2 失败（均为新增 `test_app.CatalogLayout`）、3 跳过；其余测试（含结果树首行/最坏路径/全部旧功能与 updater）通过；Build/Publish skipped，未发布/未打 tag。
- 失败 1 `test_multiline_chinese_paths_tooltip_and_full_copy`（`table.rowHeight(long_row) > 38` 在 Windows 得到 38）：
  - 根因：测试硬编码 POSIX 行距假设 `> 38`。Windows 14px 字体行距更小，2 行展示高度 `max(38, 2*lineSpacing+6)` 可等于单行基准 38，`PathWrapDelegate` 仍按列宽换行并绘制两行；测试断言未按平台实际单行基准判定。
  - 产品最小修复：`PathWrapDelegate.sizeHint` 在自然行数 ≥2 时使用 `max(single_height + 2, lines*lineSpacing + vertical_padding)`（`single_height = max(minimum_height, lineSpacing + vertical_padding)`），保证任何字体/平台下多行行高严格大于单行基准；macOS 17px 行距下原值已是 40，几何不变，证据无需改动。
  - 测试强化：`CatalogLayout.setUp` 的长嵌套路径加长为「…-客户现场实施与验收资料归档-华东华东华南分公司」，确保各平台在 1366 列宽下至少换行 2 行；测试改为动态基线 `single_baseline = 行高(根仓库单行)`、`max_two_line = max(single_baseline+2, 2*lineSpacing+8)`，断言 `natural_lines >= 2`、`rowHeight > single_baseline`、`>= 2*lineSpacing` 且 `<= max_two_line`（列宽缩到 140 后同断言）；新增小字号字体（8px，模拟 Windows 较小行距）`PathWrapDelegate.sizeHint` 仍严格大于单行基准的断言；保留省略号、tooltip、右键/Ctrl+C 完整路径断言（最坏场景测试同步改为基于实际单行基准/行距的动态上下界）。
- 失败 2 `test_old_tiny_saved_layout_auto_recovers_default`（`old_dpi_small` 未被清除）：
  - 根因：旧用例 `catalog_height=300, dpi_scale=2.0` 在宿主 DPR=1 时换算为 150px 逻辑高度，恰好贴近 3 行最小高度（macOS 约 152，Windows 表头/边框略小约 148–150）；Windows 上 150 ≥ min3 被合法保留，macOS 上 <152 被清除，测试依赖平台最小高度边界且假设宿主 DPR=1。产品 DPI 换算逻辑本身正确（按当前 DPR/保存 DPI 缩放，换算后不足 3 行才判旧极小）。
  - 测试修复：不改宿主 DPI（避免 patch Qt Window 类方法引发 PySide 崩溃），改用确定性旧极小数据 `catalog_height=60, dpi_scale=2.0`（宿主 DPR 1x→30、2x→60，均远小于实际 `win._catalog_rows_height(3)` 约 148–152），并在用例中按窗口实际最小 3 行高度断言 1x/2x 宿主 DPR 下均属旧极小；其余旧键/损坏/0/负/NaN/超大/缺字段/`row_height=0`/1 行新高度保留，均恢复默认 ≥5 行并保留 root/key 设置。
  - 审计：`CatalogLayout` 其余断言已无写死 38/固定平台行高；`test_saved_layout_scales_with_row_height_and_dpi` 使用产品基准行高 38 与 row_height 比例，Windows 语义一致。
- 验证：`py_compile *.py tools/scan_bench.py tools/catalog_layout_evidence.py`、`git -c core.whitespace=cr-at-eol diff --check` 通过；macOS 全量离屏 unittest 295 项中 294 通过、1 项 Windows 原地替换脚本实测跳过，419.562 秒，OK、无 QThread 告警（0.24/0.25/0.26 回归通过；`CatalogLayout` 7 项通过；`test_push_rejection_retries_and_same_device_conflict` 本次通过）。桌面显示与证据几何不变（macOS 复核 after-1366/800/results 仅扫描顺序导致的同行高重排与临时路径差异，布局数值一致），既有 `evidence/catalog-layout/` 保留。实际 Windows 非发布 CI 复跑待协调者用 `publish_release=false` 触发验证；未改 README/docs 开发状态、同步逻辑、version.py 或工作流。

### 8.8 横向滚动时目录文本单元格水平偏移修复（PR #15 P2 审查 r5096042934，2026-12-30）

- 复现（修改前代码 head `02a6326`）：`PathWrapDelegate.paint` 中 `_text_rect()` 返回以 x=0 为基准的局部矩形，仅执行 `rect.moveTop(option.rect.top())`；单元格背景/复选框由 `QStyle.CE_ItemViewItem` 按 `option.rect` 正确绘制，但 `QTextLayout` 行位置使用局部 `rect.left()`，在 viewport 坐标中绘制。以 QTableWidget + `PathWrapDelegate` 真实渲染到 QImage 复现（260px 目录列、长中文多行路径、勾选框）：
  - 单元格矩形 `(0,5,260,44)`：文字/复选框前景暗像素包围盒 x=[7,253]、776 px；
  - 单元格矩形 `(200,5,260,44)`（模拟向右滚动后的可见单元偏移）：错误渲染的包围盒 x=[200,253]、仅 172 px（文字停留在局部 x 位置，只剩被 clipRect 截出的右端碎片；正确应整体右移 +200 至 [207,453]）；
  - 单元格矩形 `(-60,5,260,44)`（模拟横向滚动后左移的单元格）：错误包围盒 x=[25,199]、605 px（文字偏右 60px）。
  - 主表实际拉宽列出现横向滚动条（如列 1 拉宽至 1600px、ScrollPerPixel max≈1480）并滚动后，单元格 visualRect 左移而路径文字不随单元格左移，显示错误片段。
- 修复：`PathWrapDelegate.paint` 在保留 `_text_rect()`/`sizeHint`/换行/行高计算使用局部坐标的前提下，绘制矩形改为 `QRect(option.rect.left() + local_rect.left(), option.rect.top(), local_rect.width(), local_rect.height())`，文本行位置直接使用 viewport 坐标（即同时应用 `option.rect.left()` 与 `option.rect.top()`）；`clipRect(option.rect)`、背景/复选框/焦点（`style.drawControl`）、文本色（启用/选中/禁用/`ForegroundRole`）、省略号与最多 2 行文本共享同一偏移后的绘制矩形，无横向滚动（`option.rect.left()==0` 或首列左界 0）时显示与修改前完全一致。
- 修复后验证（同渲染条件）：单元格偏移 +200 的暗像素包围盒变为 [207,453]（776 px，与基础包围盒 [7,253] 精确相差 +200）；`option.rect.left=-60` 包围盒 [0,193]、628 px（正确随单元格左移并被 viewport 左界裁剪）；启用/选中/禁用/悬停/焦点五种状态在正整数偏移（180px）与负偏移（-60px）下，将单元格裁剪区域按偏移平移后与原渲染逐像素比较，容差仅 24/255（消除样式抗锯齿 1–2 级差异），差异均为 0。独立 QTableWidget（ScrollPerPixel，列宽 280/900/300，视口 490）横向滚动条可见、max=990，滚动 0→60 时 visualRect.x 0→-60、可见目录单元格按 -60 平移后像素差异为 0，且滚动到中间（495）与最大（990）值正确。真实 `Window` 主表在 1366×768 将列 1 拉宽后横向滚动条可见、`ScrollPerPixel` 下滚动条中间/最大定位正确、长路径 tooltip 保持完整，随后恢复列宽/滚动模式。
- 测试：`test_app.CatalogLayout.test_path_delegate_paint_applies_horizontal_cell_offset_and_hscroll` 覆盖上述 QImage 逐像素偏移（5 种状态、正/负偏移、`sizeHint` 不受偏移影响）、独立 QTableWidget 真实横向滚动像素平移、真实 Window 主表拉宽列横向滚动场景；不依赖绝对字体像素位置或 antialias 精确相等，Windows/macOS 稳健；原有 8 项 `CatalogLayout` 中其余 7 项（正常无滚动、2 行省略/复制、结果树、拖动记忆、旧布局恢复、DPI 缩放、最坏路径）全部保持通过。
- 证据：修复只改变单元格左偏移非零时（横向滚动）的文本坐标，正常宽度显示不变；复核 `after-1366x768` 几何/像素相关 JSON 字段全部一致，既有 `evidence/catalog-layout/` 与 `/tmp/reporelay-catalog-layout-evidence/` 保持未改。

- 回归：`~/.venvs/reporelay/bin/python -m py_compile *.py tools/scan_bench.py tools/catalog_layout_evidence.py` 与 `git -c core.whitespace=cr-at-eol diff --check` 通过；macOS 全量离屏 unittest 296 项（基线 288 + `CatalogLayout` 8 项）中 295 项通过、1 项 Windows 原地替换脚本实测跳过，434.182 秒，OK、无 QThread 告警（0.24/0.25/0.26 回归通过；`CatalogLayout` 8 项通过）。未改同步逻辑/`version.py`/工作流/README/docs 开发状态；证据与 `/tmp/reporelay-catalog-layout-evidence/` 未改；Windows 非发布 CI 复跑与 DSH 盲验待协调者。
