# RepoRelay 0.25.0 · 多设备同步状态总览（阶段 1：核心与独立 UI 模块）

状态：阶段 1 核心/UI 与阶段 2 主窗口接入已实现并集成；0.25.0 离线回归完成，真实双设备/远端与 Windows 实机待验。目标版本 0.25.0（不修改 `version.py`，不打包、不发版）。

## 1. 范围与边界

本阶段只新增独立核心模块、独立 UI 模块与测试，不修改 `app.py`、`relay.py`、`test_app.py`、`test_relay.py`、`accounts.py`、`project_ui.py`、`README.md`、`docs/`、`CONTEXT.md`、`version.py`、`updater.py`、`build_win.py`、`.github/workflows/release.yml`、`large_files.py` 及其他 `.scratch` 规格。

- 新增：`device_status.py`（状态模型、本机远端实测、快照编解码与独立私有 Git 存储、总览聚合）、`device_ui.py`（`DeviceStatusView(QWidget)` 与 `DeviceSettingsDialog`）、`test_device_status.py`、`test_device_ui.py`、本规格。
- 复用（只读）：`relay.run`、`relay.inspect`、`relay.fetch`、`relay.scan`、`relay.ssh_url`、`relay.Stop`、`relay.MergeConflict`、`relay.MergePending`、`relay.Identity`、`relay.linked`、`accounts.Accounts`（仅集成约定引用，不在本阶段改代码）。
- 硬约束：只使用隔离临时目录与本地裸仓测试；不操作用户真实仓库同步、不连接真实 GitHub、不读写设备快照真实远端；不改现有规则文件；不打 tag、不发布 Release、不触发 `Windows Release`。

## 2. 状态模型与展示维度

### 2.1 仓库行状态（`RepoState.status`）

| 状态码 | 中文 | 判定（本机远端实测成功后） | 风险仓 |
| --- | --- | --- | --- |
| `conflict` | 冲突 | 存在未解决的合并冲突（`relay.MergeConflict`，仅索引存在未合并项；遵循 `CONTEXT.md`） | 是 |
| `diverged` | 分叉 | 本地与上游均有独有提交（`ahead > 0` 且 `behind > 0`；含无共同历史） | 是 |
| `dirty` | 本机未提交 | 非冲突/非分叉且存在未提交改动（含已暂存、未暂存、未跟踪；只记录数量 `dirty_count`） | 是 |
| `ahead` | 待推送 | 本地干净且 `ahead > 0`、`behind == 0`（含远端尚无该分支） | 是 |
| `behind` | 待拉取 | 本地干净且 `behind > 0`、`ahead == 0`（含本地尚无提交而远端已有提交） | 是 |
| `synced` | 已同步 | 远端实测一致（`ahead == 0` 且 `behind == 0`，或本地与远端均为空）且本地干净 | 否 |
| `unknown` | 未知 | 未开启/未核验远端、离线、读取失败、过期、授权失败、损坏快照、远端核验失败、无远端/游离 HEAD/进行中 Git 操作、`MergePending` 等无法确认的情况 | 是 |

- `MergePending`（`MERGE_HEAD` 存在但无未合并项）不归为「冲突」：遵循 `CONTEXT.md` 第 8 行，状态为 `unknown`、`conflict=False`，原因写明「合并待提交，请核对后执行 git merge --continue」。
- 优先级：`conflict > diverged > dirty > ahead > behind > synced`；任何无法完成远端核验或无法确认的情况一律 `unknown` 并附中文原因，绝不沿用旧值冒充当前 `synced`。其他设备快照过期或仓库核验过期后强制归为 `unknown`（`expired=True`，界面显示「未知（已过期）」）。
- 每行同时记录 `dirty`、`dirty_count`、`ahead`、`behind`、`diverged`、`conflict`，用于中文摘要与筛选，不记录任何文件路径或文件名。
- 时间语义：`verified_at` 为仓库最后核验时间（UTC ISO 8601，带 `Z` 或偏移）；本机每次实测更新为本次测量时间，失败行记录尝试核验时间；其他设备行保留其仓库 `verified_at` 与设备快照上报时间 `reported_at`（等于快照 `generated_at`）。本机行 `reported_at` 为空字符串，界面显示「—」。解析必须兼容 Python 3.10（不依赖 3.11 的 `Z` 后缀支持），拒绝无时区时间。
- 过期判定：快照 `generated_at` 超过 `expiry_seconds` 时整台设备过期；即使快照新鲜，单仓 `verified_at` 超过阈值也按该行过期处理（`unknown` + `expired=True`，保留最后核验/上报时间与来源）。未来时间超过 300 秒容差视为无效/未知（见 §3.3）。
- 多本地副本（2026-12-29 第 5 条）：同一远端同一分支存在多个本地副本时，本机测量/总览保留各副本行与各自路径；快照生成端按 `(repo_key, branch)` 聚合：各副本状态/计数/标志完全一致时去重为单条一致状态（规范摘要由状态重建，`verified_at` 取 UTC 最早值），不一致时聚合为单条 `unknown`、计数/标志归零、固定中文摘要「同仓库同分支存在多个本地副本且状态不一致，状态未知」，不得报已同步；详见 §14。

### 2.2 来源显式标注

| 来源码 | 中文 | 含义 |
| --- | --- | --- |
| `remote_live` | 远端实测 | 当前设备对业务仓库执行 `inspect` + 远端 `fetch`（不修改分支/远端配置/HEAD/提交历史；允许 Git 更新 `FETCH_HEAD`）后测得的状态与核验时间 |
| `device_report` | 设备最后上报 | 其他设备上传到快照存储的快照内容与其上报时间，不是实时状态 |

- 界面表格独立展示「来源」「最后核验时间」「上报时间」「原因」。其他设备的新鲜快照按其上报内容显示状态，但来源固定为「设备最后上报」，原因文案注明「非实时状态」；不得据此推断其他机器当前实时状态，也不得显示为「远端实测」或触发本机预览回调。
- 其他设备快照或单仓核验过期时，状态固定为 `unknown`，保留最后上报/核验时间与来源，原因写明已过期和阈值，不得显示为「已同步」。
- `RepoState.realtime`：本机远端实测行 `True`，其他设备上报行 `False`。

### 2.3 设备级状态与聚合

设备级状态码（`DeviceSummary.state`）：`ok`（正常）、`disabled`（未开启）、`offline`（离线/远端不可达/读取失败）、`empty`（空存储/无其他设备快照）、`stale`（该设备上报过期）、`auth_failed`（授权失败/凭证失效）、`corrupted`（快照格式损坏或读取失败）、`invalid`（设置/远端配置无效，如快照远端与业务远端相同或缓存目录非法）。`unknown` 用于无法归类的读取异常（按 `offline` 或 `corrupted` 记录中文原因，不静默忽略）。

总览聚合 `DeviceOverview` 字段：`enabled`、`state`、`message`（中文）、`generated_at`、`rows`（`DeviceRepoRow` 元组）、`devices`（`DeviceSummary` 元组）。

- `overview.state`：未开启为 `disabled`；设置/远端校验失败为 `invalid`；快照拉取授权失败为 `auth_failed`；离线/读取失败为 `offline`；无其他设备快照为 `empty`；拉取成功且有损坏或过期设备时为 `partial`；全部正常为 `ok`。`overview.message` 汇总中文说明（含过期/损坏数量），并始终标明其他设备状态是否未知。
- 未开启/离线/授权失败/空存储/配置无效时，`devices` 中包含本机摘要（若有）与「其他设备」占位摘要（`device_id=""`、`is_local=False`、对应状态与中文原因）；不生成其他设备状态行。
- 损坏快照生成一条未知占位行（`status=unknown`、`source=device_report`、`is_local=False`、`expired=False`），保留设备名/文件名回退标识与中文失败原因；不影响其他设备读取。
- 过期设备生成该设备各仓库的 `unknown` 行（`expired=True`），设备摘要 `state=stale`。
- 仅存在本机自己的快照文件时按 `empty` 处理（「快照远端仅有本机快照，其他设备状态未知」）。

### 2.4 过期阈值

默认 `DEFAULT_EXPIRY_SECONDS = 86400`（24 小时，可配置，设置中按小时输入，保存为正整数秒；边界判定 `>`，恰好等于阈值不算过期）。阈值适用于其他设备上报快照与单仓 `verified_at`；本机行始终以本次远端实测为准。

## 3. 跨设备状态交换（显式开启 + 独立私有存储）

### 3.1 设置模型

`DeviceSettings` 数据类字段与默认值：

```json
{
  "enabled": false,
  "remote": "",
  "branch": "main",
  "directory": "devices",
  "device_id": "",
  "device_name": "",
  "expiry_seconds": 86400
}
```

- `DeviceSettings.load(settings)` / `.save(settings)` 使用调用方传入的 QSettings 兼容对象（`value/setValue/sync`），单键 `device_status_v1` 存 JSON；默认关闭。损坏 JSON、非法字段或旧版本结构安全回退为默认值（不抛未处理异常，`last_error` 记录中文诊断，不写回）；未知顶层字段保留在 `extra` 中并在保存时原样写回。
- `validate(require_enabled=True)` 返回规范化副本或抛中文 `DeviceSettingsError`/`Stop` 类错误：启用时必须提供 `remote`（禁用时允许为空）；`branch` 须为安全 Git 分支名（禁止空、`-` 开头、`..`、`~^:?*[\`、控制字符、结尾 `.`/`.lock`、连续 `//`）；`directory` 须为安全相对 POSIX 路径（禁止绝对路径、`..`/`.` 段、反斜杠、盘符/冒号、NUL、控制字符）；`expiry_seconds` 须为非负整数且 `> 0`（严格区分 bool）；`device_id` 须匹配 `^[A-Za-z0-9_-]{1,64}$`（为空时允许生成）。
- `ensure_device()`：启用且 `device_id` 为空时生成匿名 16 位十六进制 ID（`secrets.token_hex(8)`）；`device_name` 为空时默认 `设备-<id 前 6 位>`。`device_id`/`device_name` 生成仅在启用保存时发生；对话框取消不生成、不写设置。
- `device_name` 长度上限 80，拒绝控制字符；`remote` 只保存在本机设置中，不写入快照。
- `default_store_dir()` 返回 `Path.home() / ".reporelay" / "device-snapshots"`；测试与集成可注入其他路径，绝不读写真实用户默认目录。

### 3.2 独立快照存储与凭证

- `SnapshotStore(settings, workdir, *, protected_remotes=(), protected_paths=())`：独立裸仓库缓存目录（默认见上）；只读写该缓存裸仓与快照远端分支，绝不读写业务代码仓库的分支、远端、配置或历史。
- 安全边界：`workdir` 不得是符号链接，不得等于或位于任何 `protected_paths`（工作区/业务仓库路径）内，不得是已有非裸工作仓库（存在 `.git` 目录或非空且不是裸仓）；`protected_remotes`（业务仓库远端 URL 规范化后的集合）不得与快照远端等价（去除凭据、GitHub 规范化、本地路径 `resolve()`）；违反时 `validate` 返回 `invalid` 中文错误并拒绝任何 Git 操作。本地路径型 `remote`（无 `scheme://` 且非 `user@host:path`）先 `expanduser().resolve()` 为绝对路径，避免相对缓存目录解析错位。
- 凭证：`publish/pull` 接收 `key`（`relay.Identity`、私钥路径或默认空字符串），通过 `relay.run(..., key=key)` 执行；兼容默认凭证、SSH `Identity` 与 `gh` HTTPS `Identity`；不新增 token/密码落盘，不修改全局 Git 配置或 `gh` 账号。
- 错误分类与脱敏：操作前先执行 `Identity.check()` / 私钥路径校验，失败归 `auth_failed`；Git 错误按关键字（`permission denied`、`authentication failed`、`could not read username/password`、`publickey`、`access denied`、`401/403`、`not authorized`、`terminal prompts disabled`、`gh` 未登录/超时）归 `auth_failed`，本地远端不存在/非 Git 仓库/超时/其他网络错误归 `offline`，分支不存在视为空存储，快照文件解析失败归 `corrupted`。原因文本为中文并脱敏（移除 token 形态 `gh[pousr]_…`、带凭据 URL 的用户信息、`Identity.filename` 及其文件名、家目录路径）；任何失败不得写入 token。
- 使用 Git 底层对象命令在独立缓存裸仓工作：`init --bare -b <branch>`、`config`（本地仅写 `user.name=RepoRelay`、`user.email=reporelay@localhost`、`commit.gpgsign=false`、`remote.origin.url`）、`fetch --no-tags origin +refs/heads/<branch>:refs/remotes/origin/<branch>`、`rev-parse`、`ls-tree`、`cat-file`、`hash-object`、`read-tree`、`update-index --cacheinfo`、`write-tree`、`commit-tree`、`push --no-follow-tags origin <commit>:refs/heads/<branch>`。提交说明固定为 `设备快照更新 <device_id>`，不含设备名、路径或个人信息。
- 空存储处理：空裸仓或目标分支尚不存在时 fetch 的 `couldn't find remote ref` 视为无基线（空树），首次发布创建分支；本地无提交（unborn HEAD）时用 `rev-list --count <upstream>` 计算 behind，避免对空 `HEAD` 执行三点计数。远端存在非快照/未知文件时，在本机不删除、不修改，发布保留远端树中其他路径，仅更新本设备文件。
- 原子写入与冲突：快照 JSON 以单个 blob 写入提交树（临时索引文件 + `relay.run(..., index=...)`），不存在半写文件；非强制普通 push，仅推送 `commit:refs/heads/<branch>`。多设备各写 `directory/<device_id>.json`，互不覆盖；push 被拒（远端并发更新）时重新 fetch 在新基线重建提交并重试一次；仍失败或同一路径冲突时返回中文冲突原因（`state="conflict"`），不覆盖其他设备文件、不 force push。相同设备 ID 的多台电脑会写入同一文件，以最后一次成功推送为准，冲突时提示修改设备 ID/设备名。同一 `workdir` 的 store 操作使用进程内锁串行化，避免并发刷新互相踩踏。
- 读取校验：仅接受 `directory/` 下 `.json` 普通 blob（拒绝 symlink/submodule/tree 等模式）；单文件上限 1 MiB、仓库行上限 2000；单个损坏文件记录中文错误并继续读取其他文件；`device.id` 必须等于文件名主干，否则按损坏快照处理。

### 3.3 快照格式 v1 与最小化

```json
{
  "version": 1,
  "device": {"id": "a1b2c3d4e5f60708", "name": "办公室电脑"},
  "generated_at": "2026-12-27T10:00:00Z",
  "repos": [
    {
      "key": "github:owner/repo",
      "branch": "main",
      "status": "ahead",
      "dirty": false,
      "dirty_count": 0,
      "ahead": 2,
      "behind": 0,
      "diverged": false,
      "conflict": false,
      "verified_at": "2026-12-27T09:59:50Z",
      "summary": "待推送 2 个提交"
    }
  ]
}
```

- 布局统一为 `directory/<device_id>.json`（默认 `devices/<device_id>.json`），不存在其他版本目录；JSON 使用稳定键排序与 UTF-8 编码。
- 必含字段：`version`（当前仅接受 `1`，未知版本拒绝并给中文原因）、`device.id`、`device.name`、`generated_at`、`repos[]` 的 `key`、`branch`、`status`、`dirty`、`dirty_count`、`ahead`、`behind`、`diverged`、`conflict`、`verified_at`、`summary`。
- 仓库键稳定且不含本机路径：标准 GitHub 远端（仅 `relay.ssh_url` 支持的四种形式：`git@github.com:`、`https://github.com/`、`ssh://git@github.com/`、`ssh://git@ssh.github.com:443/`）使用 `github:<owner>/<repo>`（小写，去 `.git`）；其他远端用于比较的规范化文本去凭据/末尾斜杠，本地路径 `resolve()`，计算 SHA-256 得到 `remote-sha256:<hex>`；无远端仓库按需求使用本机解析路径的不可逆 SHA-256 `path-sha256:<hex>`（仅本机熵来源，不同设备路径不同时无法匹配，且绝不写入原始路径）。原始 URL、绝对路径、工作区路径不进入快照。
- 明确禁止采集：文件内容、文件路径/文件名列表、凭据/私钥路径/token/密码、绝对路径/工作区本地路径、Git 提交说明或 diff。`summary` 仅由状态和计数生成固定中文短句，不含错误文本、路径或仓库名；`reason`（含 `MergeConflict` 可能携带的文件名、fetch 错误等诊断）仅保存在本机内存/界面，不序列化进快照。
- 读取时严格校验：字段类型（bool 与 int 严格区分、计数为非负整数）、时间带时区且可解析、`status` 合法、重复 `key+branch` 拒绝、`device_id`/文件名匹配、字符串长度上限（`key` 256、`branch` 255、`summary` 200、`device.name` 80）、语义一致性（`synced` 必须不 dirty/ahead/behind/diverged/conflict；`conflict` 须 `conflict=true`；`diverged` 须 `diverged=true` 且 ahead/behind > 0；`ahead` 须 ahead>0 且 behind=0；`behind` 须 behind>0 且 ahead=0；`dirty` 须 `dirty=true` 且 `dirty_count>0`）。未知附加字段忽略、不展示、不回写。时间无时区/非法/未来超过 300 秒：快照级记为损坏；单仓 `verified_at` 未来超过 300 秒时该行 `unknown` 并说明原因。
- 生成端多副本策略（2026-12-29 第 5 条）：`DeviceSnapshot.from_states` 按 `(repo_key, branch)` 分组聚合，不再因同键多副本让整份快照失败；一致副本去重单条，不一致副本生成 `unknown` + 固定中文摘要 `MULTI_COPY_SUMMARY`（flags/counts 全零）。读取端 `from_dict` 仍严格拒绝重复 `key+branch`（畸形快照不因生成端兼容而放宽）；`summary` 仅允许既有状态规范短句或固定 `MULTI_COPY_SUMMARY`（且仅 `unknown` 且计数/标志全零时保留），任意其他文本/路径不进入快照。详见 §14。

### 3.4 本机远端实测

- `measure_repo(path, key="", *, now=None, fetch=True) -> RepoState`：`relay.inspect` 读取分支/远端/HEAD；冲突（`MergeConflict`）归 `conflict`；`MergePending` 归 `unknown` 并保留「合并待提交」原因；其他 `Stop`（游离 HEAD、无远端、Git 操作未结束、链接/工作树等）归 `unknown` 并保留中文原因。`inspect` 失败时分支取 `symbolic-ref --short -q HEAD`（空则 `""`），远端取 `git config --get remote.origin.url`（无则按无远端/路径哈希生成键）。
- 未提交计数：`git status --porcelain=v1 -z --no-renames --untracked-files=normal --ignore-submodules=none` 条目数（已暂存/未暂存/未跟踪均计入，只保存数量，不保存名称）。
- `fetch=True` 时调用 `relay.fetch(repo, key, allow_new=True)` 取得上游提交，完成后重新 `relay.inspect(path)` 读取 HEAD/当前分支/remote/target/url 并重新 `_dirty_count(path)`；之后全部计算、`merge-base` 检查、`repo_key`/`branch`/dirty/摘要/原因均使用 fetch 后最新状态（`after`/`after_dirty`），不再使用 fetch 前 `repo.head`/`dirty`（2026-12-29 第 7 条，详见 §14）。`branch/remote/target/url` 任一变化时返回 `unknown`（使用最新身份/分支/计数，旧 ahead/behind 归零并带中文原因）；仅 HEAD 或工作区变化时按 fetch 后最新值重算（修改已跟踪文件→dirty、fetch 期间创建本地提交→ahead 等，不误报 synced）。fetch 后重读遇 `MergeConflict`→`conflict`、`MergePending`→`unknown` +「合并待提交」原因、其他 `Stop`/`OSError`→`unknown` + 中文诊断；fetch 失败仍为 `unknown` 并重读最新身份/dirty。`fetch` 前读取的 `dirty` 仅作为 fetch 失败时重读的回退。fetch 或计数失败归 `unknown`，不沿用旧值。允许 Git 更新对象库/`FETCH_HEAD`，但不得修改业务仓库分支、远端配置、HEAD 或提交历史。
- `fetch=False`（未开启快照交换时使用，禁止网络请求）：只做 `inspect` + 本地状态计数；冲突归 `conflict`，`MergePending` 归 `unknown`，`inspect` 失败归 `unknown`；本地有未提交改动归 `dirty`（摘要注明未核验远端）；本地干净归 `unknown`（原因「未开启多设备状态交换且未核验远端，状态未知」）；绝不产生「已同步」。
- `measure_workspace(root, *, key="", identity_for=None, now=None, fetch=True, exclude=None) -> WorkspaceMeasurement(repos, errors)`：复用 `relay.scan(root)` 逐仓调用 `measure_repo`；`identity_for(path) -> key` 可为各仓解析凭证（缺省使用统一 `key`）；`exclude(path) -> bool` 可选，仅作用于 `relay.scan` 发现的路径，在调用 `identity_for` 与 `measure_repo` 之前过滤（排除项零凭证解析、零测量、零 fetch）；默认 `None` 行为与返回结构不变，`scan` 错误仍保留中文信息。仓库本地路径仅保存在内存/界面的 `RepoState.repo_path`（不序列化）。（2026-12-29 第 4 条审查修复新增 `exclude` 参数，详见 §13。）
- `suggested_preview_mode(status)`：`dirty -> "snapshot"`，`ahead -> "push"`，`behind/diverged/conflict/unknown -> "sync"`。未知或错误情况下由主窗口现有预览流程再次核验并给出中文原因。

## 4. 诚实语义

| 场景 | 总览/行表现 | 中文原因示例 | 禁止行为 |
| --- | --- | --- | --- |
| 未开启 | 总览 `disabled`；仅展示调用方传入的本机可用行或 `fetch=False` 本地信息；其他设备占位为未知/未开启；不调用存储 | 「多设备同步状态交换未开启：仅展示本机可用信息，其他设备状态未知」 | 不发任何网络请求（不 pull/publish、不 fetch 业务远端）、不创建缓存/远端、不把其他设备显示为已同步 |
| 离线/远端不可达/读取失败 | 总览 `offline`；保留本机行；其他设备未知占位；不返回旧快照 | 「无法读取设备快照远端：…（其他设备状态未知）」 | 不把离线设备或旧值显示为已同步 |
| 空存储/无快照/仅本机快照 | 总览 `empty`；本机行正常，其他设备无快照 | 「快照远端暂无其他设备快照，其他设备状态未知」 | 不显示为已同步 |
| 过期 | 该设备各仓行强制 `unknown` + `expired=True`，保留最后上报/核验时间与来源；设备摘要 `stale`；单仓 `verified_at` 过期同样处理 | 「设备最后上报已超过 N 小时，已过期，不能视为实时状态；最后上报时间 …」 | 过期行不得显示为已同步 |
| 授权失败/凭证失效 | 总览 `auth_failed`；其他设备未知占位；不落盘 token | 「设备快照授权失败：…（其他设备状态未知，未保存任何 token）」 | 不静默降级为已同步，不泄露密钥/token/私钥路径 |
| 读取损坏快照 | 该文件对应设备 `corrupted`，生成未知占位行并保留失败原因 | 「读取设备快照失败：快照格式无效…；该设备状态未知，不视为已同步」 | 不中断其他设备读取，不显示为已同步 |
| 配置无效（快照远端=业务远端/缓存目录非法） | 总览 `invalid`，拒绝 Git 操作 | 「设备快照设置无效：快照远端不能与业务代码远端相同…」 | 不向业务远端推送快照，不触碰业务仓库 |
| 远端实测失败 | 对应本机仓库行 `unknown`，说明失败原因与尝试核验时间 | 「远端核验失败：…；状态未知，未沿用旧值」 | 不沿用旧值冒充当前已同步 |
| 合并待提交（`MERGE_HEAD` 无未合并项） | 本机行 `unknown`（非冲突），中文原因保留 | 「合并待提交，请核对后执行 git merge --continue」 | 不误报为冲突，不显示为已同步 |
| 同仓库同分支多本地副本（快照生成端） | 本机行保留各副本；一致副本聚合单条一致状态；不一致聚合 `unknown` + 固定中文摘要 | 「同仓库同分支存在多个本地副本且状态不一致，状态未知」 | 不拖累整份快照/其他仓库，不泄露路径，不报已同步 |
| 过期刷新/取消/关闭迟到上报 | 跳过远端写入与读取，返回中文跳过原因；不覆盖新代快照 | 「刷新已过期或已取消，已跳过旧快照上报（未写入旧状态）」 | 不写旧快照、不倒序覆盖、不阻断已完成的更新 |
| 快照上报失败 | `PublishResult.ok=False`，中文原因；本机行不受影响 | 「设备快照推送失败：…（未覆盖其他设备文件）」 | 不覆盖其他设备、不 force push、不把失败当成功 |

## 5. 独立 UI 模块（`device_ui.py`）

- `DeviceStatusView(QWidget)`：中文总览面板。构造默认 `auto_load=False`，不调用 provider、不访问网络/真实仓库/QSettings。数据由注入 provider（无参可调用对象或带 `load()` 方法的对象）返回 `DeviceOverview`；`refresh()` 递增令牌并创建 `RefreshGuard(token)`（线程安全、可取消）；旧刷新结果或旧异常晚到一律忽略（不覆盖新结果、不弹出旧错误）；`cancel_refresh()` 递增令牌使在途结果失效并取消当前 guard；`set_overview()`、关闭视图/对话框与主窗口关闭也取消当前 guard（2026-12-29 第 6 条，详见 §14）。`provider_factory` 契约保持兼容：仅当签名可接收关键字 `guard`（`POSITIONAL_OR_KEYWORD`/`KEYWORD_ONLY`）或存在 `**kwargs` 时以 `guard=` 调用，`POSITIONAL_ONLY`/无参工厂/签名探测失败时不传；普通 `provider`/`load()` 对象不接收 guard。`has_pending_workers` 以 `_workers` 非空（含刚结束但尚未在界面线程收尾的线程）判定是否仍有未收尾线程，`worker.finished` 通过 QObject 绑定槽回到界面线程收尾，最后一个 worker 移除时发射一次 `workers_idle`；关闭或关闭对话框时取消刷新、不隐藏子面板，若仍有未收尾线程则 `ignore()` 并在界面显示中文等待提示（「后台刷新仍在进行，等待结束后自动关闭…」、刷新按钮禁用、`refresh()` 返回 0），待 `workers_idle` 后在界面线程自动关闭并清理 `deleteLater()`，避免 `QThread: Destroyed while thread is still running`；`showEvent`/`reopen()` 恢复面板显示并清除关闭挂起状态。独立视图直接 `close()` 同样遵循上述延迟关闭。`DeviceStatusDialog.showEvent` 显式调用 `view.show()`，`reopen()` 显式恢复显示、清挂起并刷新。`DeviceStatusDialog` 将 Esc/`reject()`/`done()`/`accept()`/`close()`/`closeEvent` 以及隐藏后的 `close()` 全部路由到统一 `_prepare_close()`：先取消当前 guard 与刷新结果，仍有未收尾 worker 时显示中文等待提示并保持可见/延迟到 `workers_idle` 后关闭，无 worker 时才实际隐藏；`hideEvent` 仅取消 guard 不自动关闭（hide-only），随后 `close()` 才标记等待关闭；详见 §15。
- 控件：`device_filter`（全部设备/各设备）、`status_filter`（全部状态/仅风险仓/各状态码）、`search`（仓库/分支/设备/原因/摘要中文过滤）、`refresh_button`（刷新，不因加载中禁用，允许触发新刷新）、`banner`（总览状态与中文提示）、`summary_label`（总行数、可见数、风险数、刷新时间）、`table`（列：仓库、分支、设备、状态、来源、最后核验时间、上报时间、原因、操作）。空状态与错误/过期/未开启/离线/授权失败/损坏提示均为简体中文。
- 过滤：`risk_only`/状态码/设备/关键字（大小写不敏感）由 `filter_rows(rows, ...)` 实现并供 UI 使用；风险筛选覆盖 `conflict/diverged/dirty/ahead/behind/unknown`（含过期），`synced` 非风险；无结果显示中文空状态行。
- 风险行操作：仅本机（`is_local=True`、`repo_path` 存在且为目录）风险仓显示「进入预览」按钮；点击触发 `on_open_preview(repo_path, mode)` 回调并发射 `preview_requested = Signal(object, str)`（`Path`, `mode`），`mode` 来自 `suggested_preview_mode`；回调异常捕获并在横幅显示中文错误，不崩溃。其他设备行、非风险行、占位行不提供本机预览入口（显示「仅本机可操作」或空）。
- `DeviceSettingsDialog(QDialog)`：开关（默认关闭）、快照远端（`QLineEdit`）、分支（默认 `main`）、目录（默认 `devices`）、设备名、过期阈值（小时，正数，默认 24）；保存前调用 `DeviceSettings.validate()`/`ensure_device()`，错误以中文提示且不关闭；保存调用 `.save(settings)`；取消不改设置、不生成 ID。回填现有设置。

## 6. 主窗口集成约定（阶段 2，本阶段不改 `app.py`）

- 入口：菜单栏 `同步 → 多设备状态总览…`（可另加工具栏按钮「设备状态」），打开 `DeviceStatusDialog` 或嵌入 `DeviceStatusView`；设置入口 `同步 → 多设备状态设置…`（或总览面板内打开 `DeviceSettingsDialog`）。
- 设置：复用主窗口 `QSettings`（`DeviceSettings.load(self.settings)` / `.save(self.settings)`，键 `device_status_v1`），字段为开关 `enabled`、快照远端 `remote`、分支 `branch`、目录 `directory`、设备名 `device_name`、过期阈值 `expiry_seconds`；设备 ID 自动生成并持久化。
- 凭证：复用 `self.accounts`。快照存储操作使用 `self.accounts.identity(store_dir, settings.remote)`（标准 GitHub 远端按所有者自动匹配；所有者未配置时按现有规则返回未配置身份，展示授权失败中文原因，不静默降级；也可显式选择登录名）；业务仓库实测继续按现有逐仓 `self.accounts.identity(path, repo.url, self.accounts.selected(path, repo.url))`；不保存 token、不改全局账号。
- 本机仓库范围：优先复用主窗口当前 `self.repos` 中已加载仓库（含外部目录项目，不含已忽略/缺失/关联工作树）的本地路径与凭证；无现成状态时回退：先用 `relay.scan(self.root)` 发现路径并按主线程快照的忽略集（精确路径匹配）与关联工作树排除，再对未排除路径解析凭证并调用 `measure_repo(..., fetch=settings.enabled)`（即 `measure_workspace(..., identity_for=..., fetch=..., exclude=...)`）；外部目录项目同样先过滤忽略/关联工作树，忽略路径零凭证解析、零测量、零远端 fetch。总览口径与主表当前扫描结果保持一致；外部目录、忽略、缺失、工作树按主窗口现有规则处理并在总览说明。（2026-12-29 第 4 条审查修复前移过滤顺序，详见 §13。）
- 刷新时机：打开总览时、点击「刷新」时、批量同步/推送/拉取完成并已有新仓库状态后（非繁忙时）、启用或修改设备快照设置后。刷新流程（provider，在后台线程执行，配置与身份在主线程快照）：`enabled` 时先 `measure_workspace(..., fetch=True)`，再 `report_snapshot(..., is_current=...)` 上报本机快照，再 `collect_overview(..., pull_result=store.pull(key))`；未启用时仅 `collect_overview(..., pull_result=None)`，传入已有本机状态或 `fetch=False` 本地测量，不调用 `SnapshotStore`、不发网络请求。provider 捕获本次刷新 `RefreshGuard`（`_device_provider_factory(self, guard=None)`）：入口、paths/extras 每仓前、测量后、上报前后均检查 `is_current()`；过期/取消/关闭的代次返回不含旧本机行的中文 skip overview，跳过 `report_snapshot` 与远端 collect（2026-12-29 第 6 条，详见 §14）。`_refresh_device_status_if_open()` 对隐藏对话框/主窗口忙碌且存在 `is_loading`/`has_pending_workers`/`_close_pending`/`_closing` 时取消 guard（隐藏且有 worker 时设等待关闭），关闭挂起期间不启动新刷新；`invalidate()`（切换工作区/重扫入口，位于 `scan_token` 早退之前）取消设备在途刷新；`open_device_status()` 重开/新建时清除 `_close_after_device_refresh`，避免延迟关闭期间重开后被新刷新意外关闭（2026-12-29 第 8 条，详见 §15）。
- 上报 API：`report_snapshot(settings, local_statuses, *, key="", store=None, workdir=None, protected_remotes=(), protected_paths=(), now=None, is_current=None) -> PublishResult`；未启用立即返回 `disabled` 且不触网；配置/快照格式校验优先，随后 `is_current` 为假返回 `PUBLISH_STALE`（中文原因、不创建 store/不写不推）；`is_current` 传入 `SnapshotStore.publish`，在 store 锁内立即检查并在 fetch 后、commit 后、push 前与重试轮复核，过期返回 `PUBLISH_STALE` 不写入；已开始的 `git push` 无法撤回，若发生则由随后持同一锁的新代覆盖。失败原因中文展示，不阻断本机总览。
- 预览回调：`on_open_preview(repo_path, mode)`；主窗口实现校验路径在当前 `self.repos`/`self.rows` 且未忽略（不在列表中时提示先重新扫描，不暗中改主表），随后调用现有 `self.operate_mode(mode, paths=[Path(repo_path)], repo_states=...)`；后续确认、结果中心、失败重试全部复用现有 `SyncResultCenter` 与 `operate()` 流程，不新增结果模型。`self.root` 为空时提示先选择工作目录。

## 7. 测试与验收

- `test_device_status.py`：
  1. 两模拟设备 + 隔离裸仓快照远端：A/B 各自工作区含业务仓库克隆（同一本地裸业务远端 URL），A 开启并上报快照，B 拉取后看到 A 的来源为「设备最后上报」、上报/核验时间、状态与中文原因且注明非实时，自己仓库为「远端实测」；断言快照远端与业务远端完全分离，业务仓库分支、远端配置、HEAD、提交历史与工作区内容未变（允许 `FETCH_HEAD` 更新），且拒绝将快照远端配置为业务远端。
  2. 状态覆盖：仅暂存/仅未暂存/未跟踪的未提交及 `dirty_count`；待推送（含远端无该分支）；待拉取；分叉（含无共同历史）；未解决合并冲突（`MergeConflict`）；合并待提交（`MergePending` → unknown）；已同步；未知（无远端、游离 HEAD、进行中 Git 操作、远端 fetch 失败、远端分支删除）；本地 unborn HEAD 与空/非空远端；最后核验时间更新；失败后重测不沿用旧 `synced`。
  3. 诚实语义：未开启（不调用存储、不创建缓存/远端、`fetch=False` 无网络且不产生已同步）、离线（远端路径缺失/非 Git 仓库）、空存储（空裸仓/分支不存在/仅本机快照）、过期（旧时间戳、边界、单仓 `verified_at` 过期、自定义阈值，强制 unknown+expired 且不为已同步）、授权失败（失效 `Identity`/私钥缺失，原因含中文且无 token/私钥路径）、读取损坏快照（坏 JSON/缺字段/错误类型/未知版本/重复键/文件名不匹配/时间无时区，单个损坏不中断其他设备）、本机远端实测失败、其他设备新鲜快照不标实时。
  4. 快照最小化：仓库含 `SECRET_TOKEN`、敏感文件名、敏感工作区/绝对路径、带凭据远端 URL、私钥路径；断言原始 JSON 与远端 blob 不含文件内容、文件名、路径、绝对路径、工作区路径、原始 URL、凭据/token/密码、私钥路径、提交说明/diff；包含版本、设备 ID/名、UTC 时间、仓库键/分支/最小状态与固定摘要；`reason`/异常诊断不进入快照；提交身份/说明固定无个人信息。
  5. 存储与并发：首次发布到空裸仓；无全局 Git 身份可提交；重复发布幂等；两设备推送各自文件并存且保留远端既有其他文件；push 被拒后重新 fetch 重建提交并重试一次；持续拒绝返回中文冲突且不 force push；缓存目录/分支/目录/设备 ID 非法、缓存符号链接或位于受保护工作区、快照远端等于业务远端均被拒绝；同一 workdir 并发操作不损坏。
  6. 配置/时间/导入：`DeviceSettings` 往返、默认关闭、损坏 JSON 安全回退、未知字段保留、启用但 remote 空拒绝、禁用可空、`expiry_seconds` 校验、ID 自动生成与持久化、取消不生成；Python 3.10 的 `Z` 时间解析、UTC/偏移/无时区/未来时间；`repo_key` GitHub/非 GitHub/无远端；`measure_workspace` 多级仓库、扫描错误、`identity_for`；`filter_rows` 与 `suggested_preview_mode`。
  7. 多副本与刷新保护（§14）：同 `repo_key+branch` 多副本一致聚合/不一致 unknown+固定中文摘要、其他仓库保留、读取端重复仍拒绝、本机保留各副本、第二设备读取；`report_snapshot`/`publish` 的 `is_current` 过期零写入零裸仓/零 push；fetch 后可重读覆盖编辑/本地提交/分支与远端变化/冲突/MergePending/index.lock/fetch 失败/分叉/无变化且不误报 synced。
- `test_device_ui.py`（Qt 离屏，临时 QSettings/临时目录/清理线程）：
  1. 构造不调用 provider；刷新后台加载并渲染中文列、来源、时间与原因；provider 异常显示中文横幅且旧数据不冒充新结果；连续刷新/旧结果晚到不覆盖新结果；`cancel_refresh` 使在途结果失效；关闭时线程退出无警告。
  2. 筛选：仅风险仓、设备、状态码、仓库/分支/原因关键字；空结果中文提示；风险筛选覆盖各风险状态且不含 `synced`。
  3. 未开启/离线/空存储/过期/授权失败/损坏快照的中文横幅与行占位，断言对应场景不出现「已同步」。
  4. 本机风险仓「进入预览」触发 `on_open_preview(Path, mode)` 回调与 `preview_requested` 信号，参数正确；非风险/其他设备/占位行不触发；回调异常显示中文错误。
  5. `DeviceSettingsDialog` 默认关闭与默认值、启用必须填远端、分支/目录/过期小时校验中文错误、保存调用 `DeviceSettings.save()`、取消不改设置不生成 ID、启用生成 16 位十六进制 ID 并持久化、重新打开回填。
  6. `RefreshGuard` 取消幂等与并发、provider_factory 传 guard 签名兼容/旧无参契约、新刷新/set_overview/cancel 取消旧 guard、工厂异常/无 provider 取消新 guard。
  7. Esc/reject/done/accept/close/closeEvent/隐藏后 close、hide-only、状态交换开关、工作区切换、延迟关闭期间重开等关闭路径测试与断言见 §15.4。
- 隔离与清理：所有测试使用临时目录、临时 QSettings 与本地裸仓，测试结束清理并等待线程退出；不连接真实 GitHub、不读写用户真实仓库或 `~/.reporelay`。
- 验证命令：`~/.venvs/reporelay/bin/python -m py_compile *.py`、`git -c core.whitespace=cr-at-eol diff --check`、`QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v`（全量，含既有 164 项与新增测试）。

## 8. 代码前规格预审

- 审查来源：环境无 `spawn_teammate`，按规则降级为只读子智能体 `spec-reviewer`（Explore，只读，未修改任何文件）。
- 预审范围：`AGENTS.md`、`CLAUDE.md`、`README.md`、`CONTEXT.md`、`docs/开发状态.md`、`docs/开发记录.md` 最近记录、本规格、`spec.md`、`sync-ignore.md`、`performance.md`、`gh-account-auth.md`、`committed-large-files.md`，以及 `relay.py`、`accounts.py`、`app.py` 中 `operate_mode`/`approve`/`SyncResultCenter`/`QSettings`/`accounts` 相关结构。
- 审查结论（已逐条处理）：
  1. 采纳：`MergePending` 不归冲突（遵循 `CONTEXT.md`），改为 `unknown` 并保留「合并待提交」原因；`conflict` 仅对应未合并索引冲突。
  2. 采纳：明确「未开启不访问网络」范围为不调用快照存储且不执行业务远端 fetch；`measure_repo(fetch=False)` 只读本地，不产生「已同步」。
  3. 采纳：补充本机快照 `publish` 公开 API（`report_snapshot`/`SnapshotStore.publish`）、触发时机与失败语义。
  4. 采纳：统一快照布局 `directory/<device_id>.json`；`reported_at` 明确定义为快照 `generated_at`；增加单仓 `verified_at` 过期、未来时间容差、无时区拒绝、Python 3.10 `Z` 兼容与可注入 `now`。
  5. 采纳：补充设备级状态与聚合优先级、`partial/empty/invalid`、损坏/过期/离线占位语义。
  6. 采纳：增加代码级远端分离校验（快照远端不得等价于业务远端；缓存目录不得位于受保护路径/为符号链接/已有工作仓），本地相对远端绝对化。
  7. 采纳：补充完整授权失败分类与脱敏规则（`Identity.check()`、gh/Git 关键字、token/私钥/URL 脱敏）。
  8. 采纳：深化快照校验（严格类型、计数非负、重复键、语义一致性、字符串/大小/行数上限、文件名与设备 ID 匹配、只接受普通 blob、未知字段忽略不回写）与设备 ID/设备名/目录/分支安全校验。
  9. 采纳：明确缓存裸仓固定提交身份/提交说明、空裸仓与 unborn HEAD/无共同历史/分支删除算法、幂等与 push 冲突重试、同 workdir 串行化；环境变量与测试隔离注意事项写入测试约定。
  10. 采纳：明确 QThread 生命周期、旧结果/旧异常忽略、取消仅失效结果、关闭等待、provider 在主线程快照配置；`preview_requested` 使用 `Signal(object, str)`，回调异常中文提示。
  11. 采纳：修正 `measure_workspace` 的 `identity_for(path)` 签名与主窗口仓库范围约定；补充 `DeviceSettings` 加载/保存/校验/未知字段保留/取消不生成 ID。
  12. 保留并说明：无远端仓库按任务要求使用不可逆 `path-sha256`，规格明确其跨设备不匹配且不写入原始路径；`relay.fetch` 表述收窄为不修改分支/远端配置/HEAD/提交历史，允许 `FETCH_HEAD`/对象库更新。
  13. 规格优先级：本阶段范围以任务明确分工为准，不升 `version.py`、不构建/发版；阶段 2 收口项包括版本号、README/CONTEXT/开发状态/开发记录、主窗口菜单与设置入口、结果中心/预览回调联调。
- 冲突处理决定：`CONTEXT.md` 的 `MERGE_HEAD` 语义优先于草案初版归类；任务对无远端仓库的不可逆哈希键要求保留；默认发版规则按任务明确阶段边界暂缓，阶段 2 收口。未发现无法安全判断的阻塞冲突。
- 验证入口：`py_compile`、`git diff --check`、离屏全量 `unittest`（含新增 `test_device_status.py`/`test_device_ui.py`），使用临时本地裸仓与 Qt 离屏，不访问真实远端/用户仓库。

## 9. 阶段 1 实现与验证记录（2026-12-27）

### 9.1 新增文件与职责

- `device_status.py`：核心模块。
  - 常量：`SNAPSHOT_VERSION=1`、`DEFAULT_EXPIRY_SECONDS=86400`、状态码/中文标签/风险集合、来源码（`remote_live` 远端实测、`device_report` 设备最后上报、`local_only` 未核验远端本机信息）、设备级状态（含 `partial`）与设置键 `device_status_v1`。
  - 模型：`DeviceSettings`（load/save/normalized/ensure_device）、`RepoState`（含仅本机诊断 `reason`/`repo_path`，不序列化）、`DeviceSnapshot`（v1 编解码与严格校验）、`SnapshotReadError`/`PullResult`/`PublishResult`、`DeviceSummary`/`DeviceRepoRow`/`DeviceOverview`、`WorkspaceMeasurement`。
  - 函数：`repo_key`、`to_snapshot_dict`/`from_dict`、`measure_repo`/`measure_workspace`（`fetch=False` 完全离线）、`report_snapshot`、`collect_overview`、`build_overview`、`filter_rows`、`suggested_preview_mode`、`validate_branch`/`validate_directory`/`validate_device_id`/`validate_device_name`/`validate_expiry`、`redact`。
  - 存储：`SnapshotStore`（独立裸仓缓存 + Git 底层对象命令 + 非强制 push + 并发锁 + 远端同步重试/同设备冲突检测 + 路径/远端隔离校验）。
- `device_ui.py`：`DeviceStatusView(QWidget)`（中文表格、设备/状态/风险/关键字筛选、后台 QThread 刷新、旧结果/旧异常忽略、`cancel_refresh`、`preview_requested = Signal(object, str)`、`on_open_preview(repo_path, mode)` 回调与异常中文提示、关闭等待线程）与 `DeviceSettingsDialog(QDialog)`（开关默认关闭、远端/分支/目录/设备名/过期小时校验、保存生成匿名 ID、取消不写入不生成 ID）。
- `test_device_status.py`（18 项）与 `test_device_ui.py`（10 项）：全部使用临时目录、临时 QSettings 与本地裸仓，不访问真实 GitHub 或用户仓库。

### 9.2 主窗口集成约定补充示例

设置与凭证在主线程快照后交给后台 provider；仅允许当前 `self.repos`/`self.rows` 中未忽略的路径进入预览回调：

```python
settings = device_status.DeviceSettings.load(self.settings)

def provider():
    if not settings.enabled:
        local = device_status.measure_workspace(
            self.root, identity_for=lambda p: key_for(p), fetch=False).repos
        return device_status.collect_overview(settings, local)
    active = settings.normalized().ensure_device()
    local_states = [...]  # 复用 self.repos 对应路径测量；measure_workspace(..., fetch=True)
    store_dir = device_status.default_store_dir()
    key = self.accounts.identity(store_dir, active.remote)
    protected_remotes = [repo.url for repo in self.repos.values()]
    protected_paths = [self.root, *(repo.path for repo in self.repos.values())]
    store = device_status.SnapshotStore(
        active, store_dir, protected_remotes=protected_remotes,
        protected_paths=protected_paths)
    device_status.report_snapshot(
        active, local_states, key=key, store=store,
        protected_remotes=protected_remotes, protected_paths=protected_paths)
    return device_status.collect_overview(
        active, local_states, key=key, store=store,
        protected_remotes=protected_remotes, protected_paths=protected_paths)

view = device_ui.DeviceStatusView(
    self, provider=provider,
    on_open_preview=lambda path, mode: self.operate_mode(
        mode, paths=[path], repo_states={path: relay.inspect(path)}))
```

- 刷新完成后可连接 `view.updated` 同步主窗口刷新按钮/日志；批量同步或重新扫描结束后调用 `view.refresh()`。
- `on_open_preview` 需先确认路径在当前 `self.repos`/`self.rows` 且未忽略；不在列表时提示重新扫描，不暗中改主表；随后复用 `operate_mode`/`approve`/`SyncResultCenter` 与失败重试。

### 9.3 验证结果（macOS，Python 3.10 虚拟环境，Git 2.50.1）

- `~/.venvs/reporelay/bin/python -m py_compile *.py`：通过。
- `git -c core.whitespace=cr-at-eol diff --check`：通过。
- 新增测试：`test_device_status.py` 18 项 + `test_device_ui.py` 10 项，28 项全部通过（约 10.2 秒）。
- 离屏全量：`QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v` 共 192 项（既有 164 项 + 新增 28 项），191 项通过、1 项跳过（`test_windows_updater_script_replaces_files_and_cleans_stale_internal`，Windows 原地替换脚本实测），最终复跑耗时 173.024 秒，OK。
- 双设备隔离验证要点：设备 A/B 共用同一本地裸业务远端 URL、各自独立工作区与独立裸快照远端；A 上报后 B 拉取看到来源「设备最后上报」与上报/核验时间且注明非实时，B 自己仓库为「远端实测」；业务裸远端 refs/config/HEAD/log 与工作区不变（允许 `FETCH_HEAD` 更新），快照远端仅含 `devices/<device_id>.json`，并拒绝将快照远端配置为业务远端；未开启时创建存储即断言失败、无网络/缓存/远端写入；离线/空存储/过期/授权失败/损坏快照/未来时间均不显示为已同步。
- 快照最小化验证：原始 JSON 与远端 blob 断言不含文件内容、文件名、绝对路径、工作区路径、远端路径、凭据/token/私钥路径、个人提交身份；字段集合严格为约定最小集合；`reason` 与异常诊断不进入快照。

### 9.4 历史阶段 1 说明与仍待现场验证

- 历史阶段 1 未修改 `app.py`/`relay.py`；菜单、设置项、`on_open_preview` 联调及结果中心接入已由阶段 2 完成，详见本规格 §10/§11。该阶段边界不是当前待办。
- 真实 GitHub 私有快照远端、SSH/gh 双授权真实网络、两台真实设备跨机验证与 Windows 实机仍待现场验证；当前验收证据为隔离本地裸仓与 Qt 离屏测试。
- 阶段 1 执行时 `version.py` 为 0.24.0，且该阶段未改版本、README/docs/CONTEXT、未构建、未打 tag、未创建或更新 Release、未触发 `Windows Release` 工作流；阶段 2 后续已完成 0.25.0 版本与文档收口。以上仅为历史阶段记录，不表示当前版本或文档仍未完成。

## 10. 阶段 2 集成：增量规格预审与实施约定（2026-12-27）

### 10.1 预审范围与来源

- 审查来源：环境无 `spawn_teammate`，按规则降级为只读子智能体 `spec-reviewer`（Explore，只读，未修改任何文件），并在结论中注明限制。
- 预审范围：`AGENTS.md`、`CLAUDE.md`、`README.md`、`CONTEXT.md`、`docs/开发状态.md`、本规格（§5/§6/§9.2）、`scan-performance.md`、`app.py`（合并 ② 后）、`device_status.py`、`device_ui.py`、`accounts.py`、`relay.py`、`test_app.py`/`test_device_ui.py`/`test_scan_performance.py`。
- 分支前置：本工作位于集成分支 `SYNTEC-20104411/reporelay-025-integration`，先 `--no-ff` 合并 `origin/SYNTEC-20104411/reporelay-scan-perf`（`b7db89d`）与 `origin/SYNTEC-20104411/reporelay-025-docs`（`5bf0fdc`），两者与本阶段 1 文件集无冲突；合并后 `version.py=0.25.0`，`app.py`/`relay.py` 已含 ② 的分代扫描/增量/取消改动，新增 `device_status.py`/`device_ui.py`/`device_status`/`scan_bench.py`/`test_scan_performance.py`。

### 10.2 审查结论与处理决定

> 注：本段为阶段 2 当时记录；其中 provider/关闭等待等描述已被 §12/§14 修订（现行契约见 §5、§6、§14）。

1. 采纳（API 现状）：`collect_overview` 实际签名为 `collect_overview(settings, local_statuses=(), *, key="", store=None, workdir=None, protected_remotes=(), protected_paths=(), now=None)`，内部调用 `store.pull(key)`，无 `pull_result` 参数；§6 中 `collect_overview(..., pull_result=store.pull(key))` 的伪代码以实际接口为准，集成使用 `collect_overview(active, local_states, key=key, store=store, ...)`，不改动 `device_status.py` 公共 API。
2. 采纳（诚实语义）：配置无效（启用但远端为空、分支/目录/过期阈值非法、设备 ID 未生成、快照远端等于业务远端、缓存目录非法）统一产出 `state=invalid` 的中文总览，不提前抛异常退化为“保留上次结果”，配置无效时本机测量使用 `fetch=False`，不执行快照 Git 操作；本机无可测量仓库时不调用 `report_snapshot` 上报空快照，避免覆盖本机已有快照；主窗口正在扫描/执行/等待确认时总览刷新仅做本机 `fetch=False` 测量并提示“任务进行中，未核验远端/未上报快照”，不发布部分快照。
3. 采纳（未开启隔离）：`Window.device_store_dir` 默认仅保存 `None`，仅在 `enabled` 分支或设置对话框显式路径需求时解析 `device_status.default_store_dir()`；默认关闭时 provider 不构造 `SnapshotStore`、不调用 `report_snapshot`/`store.pull`、不调用 `relay.fetch`、不创建缓存/远端目录；无扫描行时的 `measure_workspace` 回退遵循忽略集与关联工作树排除，并补充外部目录项目。
4. 采纳（线程边界）：`DeviceStatusView` 增加可选关键字参数 `provider_factory=None`（保留既有 `provider` 无参可调用/`load()` 契约）。`refresh()` 在主线程调用 `provider_factory` 生成携带不可变配置快照的 provider（每次重新 `DeviceSettings.load(self.settings)`、读取 `self.rows`/`self.repos` 路径与 `accounts.identity` 凭证），后台 `QThread` 只执行该 provider；工厂异常按中文横幅处理并先递增令牌使旧结果失效。
5. 采纳（对话窗与线程生命周期）：总览使用非模态 `DeviceStatusDialog.show()` 单实例，重复打开时置前并刷新；`DeviceStatusDialog.closeEvent` 显式关闭 `DeviceStatusView`（取消刷新并等待工作线程），主窗口 `closeEvent` 先关闭总览对话框；关闭等待沿用视图既有 3 秒预算。保留 `DeviceStatusView(auto_load=False)` 构造不调用 provider。（2026-12-29 修订：本条“显式关闭 view / 3 秒预算”已由 §12 取代：关闭不再隐藏子面板，也不再等待 3 秒后接受关闭，改为取消刷新 + 延迟自动关闭与主窗口非阻塞重试。）
6. 采纳（预览回调）：`on_open_preview` 依次校验 `self.root`、主窗口 `busy/worker/download_worker/scan_token/confirming` 忙碌或扫描中 guard、模式合法、路径规范化且存在/为目录/非链接、未忽略、在 `self.rows` 且在 `self.repos`（确认/待提交合并、无远端、地址不匹配等未就绪行给出中文原因，不绕过检查）、`inspect` 重新读取与清单地址核对；通过后仅 `table.selectRow` 定位（不改任何行勾选状态），调用现有 `self.operate_mode(mode, paths=[target], repo_states={target: repo})`，完整复用 `confirm`/结果中心/失败重试/已提交大文件检查；失败记日志并抛出中文 `Stop`，由 `DeviceStatusView` 横幅展示，不弹阻塞式 `QMessageBox`。
7. 采纳（凭证）：`DeviceSettingsDialog` 增加可选 `accounts` 与 `credential_path` 关键字参数，显示访问凭证下拉（`accounts.options/bind`），保存设置成功后才绑定选择，取消不绑定；主窗口通过同一 `store_dir`（`window._device_store_dir()`）传入设置对话框与 provider，provider 使用 `accounts.identity(store_dir, active.remote)`。无命名账号配置时沿用 `accounts` 现有默认凭证规则；显式选择未配置账号或不适用的 gh 身份时由 `Identity.check()` 归为 `auth_failed` 中文原因，不静默降级、不落盘 token。
8. 采纳（脱敏）：本机测量行原因使用 `device_status.redact(..., secret_paths=...)` 脱敏（覆盖 token、带凭据 URL、私钥路径/文件名）；发布失败信息使用 `PublishResult.message` 追加到总览 `message`，不阻断本机行。
9. 采纳（刷新时机）：总览打开/刷新按钮/设置保存成功后/`rescan_single` 成功后刷新；主窗口 `finish()` 在 `set_busy(False)`、`worker=None` 且 `after()` 执行后，对标题 `扫描`/`保存快照`/`推送`/`同步`/`拉取` 且总览可见时刷新；扫描取消后刷新使旧行失效；总览刷新不复用扫描缓存，同步预览/执行继续实时复核。
10. 采纳（阶段边界）：本次仅完成阶段 2 的“主窗口接入与集成验证”代码子阶段；`README.md`、`docs/开发状态.md`、`docs/开发记录.md`、`version.py`、`CONTEXT.md` 不在本次文件边界内，最终 0.25.0 文档收口交由后续 Copilot worker（该后续收口已完成）；合并后 `version.py` 已为 `0.25.0`，本次不再修改版本号、不构建、不打 tag、不发布、不触发工作流。

### 10.3 冲突处理与验证入口

- 未发现无法安全判断的阻塞冲突；上述决定覆盖审查提出的 P0/P1 项。
- 集成方案：`app.py` 增加 `import device_status`/`import device_ui`、`DeviceStatusDialog` 调用与菜单入口；`device_ui.py` 最小扩展 `provider_factory`、`DeviceStatusDialog` 与凭证下拉；新增 `test_device_integration.py`（菜单/设置、默认关闭隔离、两模拟设备+独立裸快照远端、过期/离线/授权失败中文原因、筛选/刷新、风险仓进入现有预览确认取消/确认与结果中心、业务仓库不被污染、扫描 guard）。
- 验证入口：`~/.venvs/reporelay/bin/python -m py_compile *.py`、`git -c core.whitespace=cr-at-eol diff --check`、`QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v`（全量，含 ② 170 项、① 28 项与集成新增测试）、可选 `QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python tools/scan_bench.py`（2026-12-29 起基准脚本由根目录迁至 `tools/scan_bench.py`，本节旧路径仅指迁移前）；仅使用临时目录、临时 QSettings 与本地裸仓，不连接真实 GitHub、不读写 `~/.reporelay` 或用户真实仓库。

## 11. 阶段 2 主窗口接入实现与验证记录（2026-12-27）

### 11.1 集成分支与合并

- 分支：`SYNTEC-20104411/reporelay-025-integration`，从 `SYNTEC-20104411/reporelay-device-core`（`3321d69`）创建，不覆盖原分支与 PR #9。
- `git merge --no-ff origin/SYNTEC-20104411/reporelay-scan-perf`：合并 `589907e`（含 `b7db89d` 扫描性能优化：`app.py`/`relay.py` 分代/增量/取消、`test_scan_performance.py`、`scan_bench.py`、`scan-performance.md`），无冲突。
- `git merge --no-ff origin/SYNTEC-20104411/reporelay-025-docs`：合并 `242cf2d`（含 `5bf0fdc` 版本与文档准备：`version.py=0.25.0`、`README.md`、`docs/开发状态.md`、`docs/开发记录.md`），无冲突。
- 合并后确认 `app.py`/`relay.py` 已含 ② 改动，`version.py=0.25.0`，`device_status.py`/`device_ui.py`/`test_device_status.py`/`test_device_ui.py`/`test_scan_performance.py`/`scan_bench.py` 均在。

### 11.2 主窗口接入实现

> 注：本段为阶段 2 当时实现记录；后续已由 §12（总览生命周期/慢刷新延迟关闭）、§13（忽略过滤）、§14（多副本聚合、刷新代次上报保护、fetch 后重读本地状态）修订，旧描述以最新章节为准。

- `app.py`：
  - `同步` 菜单新增 **多设备状态总览…** 与 **多设备状态设置…**；`Window` 新增可选 `device_store_dir` 关键字参数（默认 `None`，惰性解析 `device_status.default_store_dir()`，便于测试/集成隔离）。
  - 设置：`open_device_settings()` 打开 `DeviceSettingsDialog`（传入 `self.accounts` 与同一 `store_dir` 作为访问凭证绑定路径），读取/写入 `QSettings` 键 `device_status_v1`；默认关闭；取消不写设置、不生成 ID、不绑定凭证；保存后记中文日志并在总览可见时刷新。`DeviceSettingsDialog` 增加访问凭证下拉（`accounts.options/bind`），保存成功后才绑定。
  - 总览：`open_device_status()` 打开非模态单实例 `DeviceStatusDialog`（`DeviceStatusView` 通过 `provider_factory` 刷新，构造/刷新不阻塞 UI，沿用后台 `QThread`、旧结果/旧异常忽略、筛选、刷新按钮与关闭清理）；重复打开置前并刷新；主窗口 `closeEvent` 先关闭总览对话框。
  - 数据来源：`_device_provider_factory()` 在主线程快照 `root`、`DeviceSettings`（每次刷新重新加载）、当前 `self.rows`/`self.repos` 路径与 `accounts.identity` 凭证、`store_dir`、`protected_remotes`/`protected_paths`、忙碌/扫描状态；后台 provider 执行。未开启仅对本机路径 `measure_repo(fetch=False)` 并 `collect_overview(未开启)`，不构造 `SnapshotStore`、不调用 `report_snapshot`/`pull`、不 `fetch`、不创建缓存/远端；无扫描行时回退 `measure_workspace` 并按忽略集/关联工作树排除，补充外部目录项目。开启后先校验设置与存储配置（无效时 `invalid` 中文总览且只用离线本地信息，不执行 Git 操作），再 `measure_repo(fetch=True)` → `report_snapshot` → `collect_overview(store=store)`；上报失败追加中文提示不阻断本机行；本机无可测量仓库时不上报空快照；主窗口忙碌/扫描中刷新只做离线本地测量并提示未核验/未上报，避免发布部分快照。本机行原因经 `device_status.redact(..., secret_paths=...)` 脱敏。
  - 刷新时机：打开总览/刷新按钮/设置保存后/`rescan_single` 成功后；`finish()` 在 `worker=None`、`set_busy(False)` 且 `after()` 执行后，对标题 `扫描`/`保存快照`/`推送`/`同步`/`拉取` 且总览可见时刷新；扫描取消后刷新使旧展示失效。总览测量不复用扫描缓存，不改变同步预览/执行的实时复核。
  - 风险仓进入已有预览：`open_device_preview(path, mode)` 校验 `self.root`、`busy/worker/download_worker/scan_token/confirming` 忙碌或扫描中 guard、模式、路径解析与目录存在、非链接/关联工作树、未忽略、在 `self.rows` 且在 `self.repos`（冲突/待提交合并/无远端/地址不匹配等未就绪行给出中文原因）、`inspect` 重新读取及清单地址核对；通过后仅 `table.selectRow`/滚动定位（不改任何行勾选状态），调用现有 `operate_mode(mode, paths=[target], repo_states={target: repo})`，复用 `confirm`/结果中心/失败重试/已提交大文件检查；拒绝时记日志并抛出中文 `Stop` 由总览横幅显示，不弹阻塞式 `QMessageBox`。
- `device_ui.py`（最小扩展）：`DeviceStatusView` 增加可选 `provider_factory`（`refresh()` 主线程调用并重置令牌，工厂异常显示中文横幅）；新增 `DeviceStatusDialog`（非模态、设置/关闭按钮、关闭时调用视图 `closeEvent` 取消刷新并等待线程）；`DeviceSettingsDialog` 增加可选 `accounts`/`credential_path` 访问凭证下拉。
- 新增 `test_device_integration.py`（6 项）：菜单与设置对话框打开/取消/保存、凭证选择绑定与取消、默认关闭无网络/无快照存储访问、两模拟设备+独立本地裸快照远端（远端实测+设备最后上报+刷新感知变化+上报失败提示+业务仓库与远端不被污染+快照远端等于业务远端 invalid）、过期/损坏/离线/授权失败/无效设置中文原因、风险仓按钮触发已有预览确认取消/确认并走结果中心与 mode 映射、未就绪/已忽略/不存在/不在列表/非法模式/扫描中确认中 guard、`provider_factory` 主线程快照与后台执行/异常/对话框关闭。
- 未修改 `device_status.py`、`relay.py`、`accounts.py`、`large_files.py`、`updater.py`、`build_win.py`、`.github/workflows/release.yml`、`version.py`、`README.md`、`docs/`、`CONTEXT.md` 及其他 `.scratch` 规格。

### 11.3 验证结果（macOS，Python 3.10 虚拟环境，Git 2.50.1）

- `~/.venvs/reporelay/bin/python -m py_compile *.py`：通过。
- `git -c core.whitespace=cr-at-eol diff --check`：通过。
- 新增集成测试：`QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest test_device_integration -v` 共 6 项全部通过，约 10.8 秒。
- 定向回归：`test_scan_performance test_device_status test_device_ui test_app.Desktop.test_menubar_actions_and_visibility` 共 35 项全部通过，12.044 秒。
- 离屏全量：`QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v` 共 204 项，203 项通过、1 项跳过（Windows 原地替换脚本实测），最终复跑 189.061 秒，OK（含 ② 170 项、① 28 项与集成新增 6 项）。
- 基准：`QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python scan_bench.py`（2026-12-29 迁移后现行命令为 `tools/scan_bench.py`）通过（30/100 仓冷热各 3 轮全部有效，约 4.7 秒；100 仓冷首行约 15～17 ms、完成约 173～244 ms，热首行约 30～38 ms、完成约 177～206 ms）。

### 11.4 已知限制与后续

- 本次只完成阶段 2 的代码集成与离线集成验证；`README.md`/`docs/开发状态.md`/`docs/开发记录.md` 的 0.25.0 最终文档收口按文件边界交由后续 Copilot worker（该后续收口已完成）；本次未改版本号、未构建、未打 tag、未发布、未触发 `Windows Release` 工作流、未合并/批准 PR。
- 总览关闭沿用阶段 1 视图的 3 秒等待预算；真实网络下超过 3 秒的 Git 子进程仍可能继续到结束，后续可评估在关闭时更细粒度取消。（2026-12-29 修订：已按 §12 改为不阻塞关闭的延迟关闭，线程结束前不销毁视图/对话框，主窗口退出同样等待后台刷新安全收尾，不再以 3 秒等待后强制接受关闭。）
- 真实 GitHub 私有快照远端、SSH/gh 双授权真实网络、两真实设备跨机同步与 Windows 实机仍待现场验证；当前集成测试仅使用临时本地裸仓与 Qt 离屏。

## 12. 第 1/2 轮：PR #10 未解决审查修复、复现验证与基准迁移（2026-12-29）

> 注：本节记录第 1-3 条审查修复；provider 刷新代次上报保护、fetch 后重读与多副本聚合等后续增量见 §14（取代本节中仅忽略 UI 令牌/旧 provider 流程的描述）。

### 12.1 代码前规格预审

- 审查来源：环境无 `spawn_teammate`，按 `AGENTS.md` 第 5 节降级为只读子智能体 `spec-reviewer`（Explore，只读，未修改任何文件），并在结论中注明限制；预审任务要求沿用当前模型配置。
- 预审范围：`AGENTS.md`/`CLAUDE.md`（第 5 节规格预审、第 2 节脚本位置硬规则）、`README.md`、`CONTEXT.md`、`docs/开发状态.md`、`docs/开发记录.md` 最近记录、本规格 §5/§10/§11、`scan-performance.md`、`device_ui.py`、`app.py`（`open_device_status`/`open_device_settings`/`closeEvent` 与设备 provider）、`scan_bench.py`、`test_device_ui.py`、`test_device_integration.py`、`test_scan_performance.py`，并只读查看 PR #13 提交 `39ca3bd`。
- 审查结论与处理决定（逐条采纳）：
  1. 线程收尾判定改用 `_workers` 非空（`has_pending_workers`），不以 `isRunning()` 单独判定，避免 `start()` 后立即关闭或 `finished` 已发出但槽未处理时销毁运行中线程；`_workers.discard` 与 `workers_idle` 仅在界面线程 QObject 绑定槽中执行，最后一个 worker 移除时只触发一次。
  2. `worker.finished` 改为连接 `DeviceStatusView._on_worker_finished` 绑定槽，再用 `sender()` 定位 worker，替代原先无 QObject 接收者上下文的 lambda；新增测试断言收尾执行线程为主线程、`workers_idle` 只触发一次。
  3. 自动关闭与主窗口重试保持幂等：`closeEvent` 仅在无未收尾线程时接受；`workers_idle` 自动关闭前确认 `_close_pending` 且无未收尾线程并重置状态；`showEvent`/`reopen()` 清空挂起与关闭提示并恢复 `view.show()`；挂起期间禁用刷新且 `refresh()` 返回 0，用户重新打开会取消挂起并刷新；主窗口仅在关闭请求被延迟时保留一次性 `_close_after_device_refresh` 标记，空闲后经 `QTimer.singleShot(0, self.close)` 走完整关闭流程，重复关闭不重复提示；主窗口不使用模态 `warn`/`QMessageBox`，改在 `summary` 与 `details` 日志显示中文非阻塞提示。
  4. 不再保留“`wait(3000)` 超时后仍接受关闭”的唯一保障：视图提供不隐藏面板的取消/等待关闭接口（`begin_close_wait`/`end_close_wait`/`has_pending_workers`/`workers_idle`）；`DeviceStatusDialog.closeEvent` 不调用 `self.view.close()`，避免显式隐藏子面板；`DeviceStatusView.closeEvent` 直接关闭视图时也同样延迟到线程收尾后隐藏；更新测试 tearDown 为先取消、等线程收尾再关闭，避免残留挂起。
  5. 同步更新过期规格结论：已修订 §5 现行 UI 契约并删除不存在的 `wait_until_idle(timeout)` 承诺；在 §10.2 第 5 条、§11.4 标注被本节取代；§10.3/§11.3 与 `scan-performance.md` 现行运行入口改为 `tools/scan_bench.py`，历史记录保留并注明旧路径所指。
  6. `tools/scan_bench.py` 在导入 `app`/`catalog`/`relay` 前把仓库根插入 `sys.path`，不依赖 `tools/__init__.py`；语法检查补充 `tools/scan_bench.py`（`py_compile *.py` 不覆盖子目录）；自动化测试使用隔离临时 `HOME` 子进程验证运行入口与 12 行 30/100 仓结果，不把 `docs/` 中禁止修改的历史引用作为失败条件。
  7. 下轮与 PR #13 的衔接按修改/删除冲突处理：`39ca3bd` 修改的根 `scan_bench.py` 隔离改动需迁移并应用到 `tools/scan_bench.py`，同步更新 #13 测试的 `import scan_bench` 与 0.26.0 规格路径；本轮不合并、不修改 #13，不提前加入 `plan_path`/`scheduled_tick_ms`。
- 冲突处理：无无法安全判断的阻塞冲突；旧规格中的“关闭 view / 3 秒等待预算”与本次审查要求冲突，以当前任务要求与 Codex 审查意见为准，按上述修订记录。

### 12.2 三项未解决审查的复现与修复

- 复现命令（修改前，仓库根，离屏 Qt，仅注入空 provider，不访问真实网络/仓库）：
  `QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python - <<'PY' ... DeviceStatusDialog.show/close/show ...`；另用 `threading.Event` 阻塞 provider，调用 `dialog.close()` 并检查耗时/窗口可见性/`_workers` 运行状态。
- 复现证据：
  1. P2 面板不可见：`dialog.show(); dialog.close(); dialog.show()` 后 `view.isVisible=False`、`table.isVisible=False`、`refresh_button.isVisible=False`、`device_filter.isVisible=False`（关闭时 `self.view.close()` 显式隐藏子面板，重开仅 `show()` 对话框不恢复显式隐藏的控件）。
  2. P2 慢线程销毁风险：慢 provider 阻塞时 `dialog.close()` 返回耗时 `3.00s`，`dialog.isVisible=False`，但 `workers running: [True]`；主窗口 `closeEvent` 同样未检查设备刷新线程，关闭后仍可能销毁运行中 `QThread`。
  3. P1 脚本位置：仓库根 `scan_bench.py` 存在、`tools/` 不存在；根脚本依赖从当前目录导入同目录模块。
- 修复：
  1. `device_ui.py`：`DeviceStatusDialog.closeEvent` 不再调用 `view.close()`，改为 `view.cancel_refresh()` 后按 `has_pending_workers` 决定接受或设置 `_close_pending`、显示中文等待横幅（刷新按钮禁用）并 `event.ignore()`；`workers_idle` 后自动关闭；`showEvent` 与 `reopen()` 显式 `view.show()` 并清除挂起；`DeviceStatusView.closeEvent` 同步改为延迟关闭。`app.py`：`open_device_status()` 复用对话框时调用 `reopen()`；主窗口 `closeEvent` 在设备刷新未收尾时调用 `dlg.close()`、设置 `_close_after_device_refresh`、在 `summary`/`details` 显示非阻塞中文提示并 `ignore()`，`_device_view_idle` 在线程全部收尾后经 `QTimer.singleShot(0, self.close)` 重试完整关闭；无设备线程时关闭行为保持不变。
  2. `tools/scan_bench.py`：由根 `scan_bench.py` 迁移（删除根文件），插入仓库根到 `sys.path`；`test_scan_performance.py` 新增迁移/隔离运行/规格引用校验；`scan-performance.md` 现行入口同步为 `tools/scan_bench.py` 并补迁移/下轮衔接记录。
- 新增/扩展测试覆盖：
  - `test_device_ui.py`：对话框反复关闭/重开 4 次后仓库表格、设备/状态筛选、搜索、刷新按钮与底部关闭按钮可见可操作；挂起关闭期间再次 `reopen()` 取消挂起并正常完成刷新；慢 provider（保持超过旧 3 秒等待）关闭立即返回、对话框保持可见、中文等待提示、事件循环处理定时器、释放后自动关闭且运行线程被安全收尾、晚到结果被丢弃；两个并发 worker 时 `_worker_finished` 与 `workers_idle` 仅在主线程执行且 `workers_idle` 只触发一次；`TimeoutError("模拟远端超时")` 显示中文失败原因、保留上次结果提示、不显示已同步。
  - `test_device_integration.py`：菜单反复打开/关闭总览 4 次，控件可见且行数据/刷新可用；主窗口在慢设备 provider 挂起超过 3 秒时关闭不隐藏、不销毁线程、不弹模态 `warn`/`QMessageBox`、`summary`/日志显示中文延迟关闭提示、重复关闭幂等，释放后对话框与主窗口自动关闭。
  - `test_scan_performance.py`：根目录无 `scan_bench.py`、`tools/scan_bench.py` 存在、规格现行入口与 #13 衔接说明存在；隔离临时 `HOME` 子进程从仓库根运行 `tools/scan_bench.py`，退出 0、30/100 仓冷热各 3 轮共 12 行有效、每轮 Git 调用 3 次、临时 HOME 不生成 `.reporelay`。

### 12.3 与 PR #13（0.26.0）及下轮衔接

- 本轮 PR #10 基于 `3142698` 追加修复/迁移/记录提交，不合并、不改动 PR #13（当前 head `cf6597a`，仍以 `3142698` 为祖先基础，未合并）、不改 main、不碰 `version.py`/`scheduled_sync.py`、不构建、不打 tag、不发布；本轮推送后的 PR #10 最新 head 以 `origin/SYNTEC-20104411/reporelay-025-integration` 与 GitHub PR #10 为准。
- 未合并 PR #13 含提交 `39ca3bd`：为根 `scan_bench.py` 的 `app.Window(...)` 构造加入临时 `plan_path`、`scheduled_tick_ms=0`，并新增哨兵计划文件隔离测试；本轮不将其合入，也不修改 #13 分支。
- 下轮（第 2/2 轮：定时同步执行安全、任务互斥与状态刷新）在更新后的 PR #10 上整合 #13 时，必须保留 `39ca3bd` 的 `plan_path`/`scheduled_tick_ms=0` 隔离改动与哨兵测试，并把路径/测试导入同步到 `tools/scan_bench.py`（`from tools import scan_bench` 或显式路径加载），避免遗漏隔离或残留根路径引用；叠加方式与参照提交详见 `scan-performance.md` §3。本轮 0.25.0 尚无定时同步，不引入 `plan_path`/`scheduled_tick_ms` 参数。

### 12.4 验证结果（macOS 26.3 arm64，Python 3.10.20，Git 2.50.1，PySide6 6.10.3）

- 语法与差异：`~/.venvs/reporelay/bin/python -m py_compile *.py tools/scan_bench.py` 通过（同时覆盖 `*.py` 与子目录 `tools/scan_bench.py`）；`git -c core.whitespace=cr-at-eol diff --check` 通过。
- 定向测试：`QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest test_device_ui -v` 共 13 项全部通过（3.533 s）；`... -m unittest test_device_integration -v` 共 8 项全部通过（11.987 s）；`test_scan_performance.ScanPerformance.test_scan_bench_moved_to_tools_and_runs_isolated` 通过（4.727 s，含隔离 HOME 子进程基准）。
- 基准：`HOME=$(mktemp -d) QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python tools/scan_bench.py` 退出 0，30/100 仓冷热各 3 轮共 12 行全部有效，每轮 Git 调用 3 次；临时 HOME 未生成 `.reporelay`，未读写真实 `~/.reporelay` 或真实计划；数据与中位数对比见 `scan-performance.md` §2。
- 离屏全量：`QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v` 共 210 项，209 项通过、1 项跳过（`test_windows_updater_script_replaces_files_and_cleans_stale_internal`，Windows 原地替换脚本实测），耗时 208.715 s，OK；覆盖 0.24.0 三项 P0、0.25.0 多设备/扫描性能与本次新增回归，未弱化既有断言，测试资源为临时目录/临时 QSettings/本地裸仓，未连接真实 GitHub，日志中无 `QThread: Destroyed` 告警。
- 文件边界：仅修改/迁移清单内文件（`device_ui.py`、`app.py`、`tools/scan_bench.py`、根 `scan_bench.py` 删除、`test_device_ui.py`、`test_device_integration.py`、`test_scan_performance.py`、本规格、`scan-performance.md`）；未改 `README.md`、`docs/开发状态.md`、`docs/开发记录.md`、`version.py`、`CONTEXT.md`、`relay.py`、`large_files.py`、`scheduled_sync.py`、`.github/workflows/release.yml`、`updater.py`、`build_win.py`；未合并/修改 PR #13 或 main、未打 tag、未发布、未触发 Windows Release 工作流。
- 待办/边界：`README.md`/`docs/开发状态.md`/`docs/开发记录.md` 最终文档收尾由后续 Copilot worker 负责；真实 GitHub 私有快照远端、SSH/gh 真实网络、真实双设备与 Windows 实机由后续独立盲验 worker 负责。

## 13. 第 1/2 轮返工：PR #10 第 4 条审查（忽略仓库不可触发远端访问，2026-12-29）

> 注：本节记录第 4 条忽略过滤修复；§13.4 所述正常仓 inspect 次数因 §14 新增 fetch 后重读而增加（fetch 前后各一次 inspect 及 dirty 重读），其余以 §14 为准。

### 13.1 代码前增量规格预审

- 审查来源：环境无 `spawn_teammate`，按 `AGENTS.md` 第 5 节降级为只读子智能体 `spec-reviewer`（Explore，只读，未修改任何文件）；未传入模型覆盖参数，沿用父会话原模型配置（`ccs-claude-syntecdsh--szit/deepseek-v4.1-flash[1m]`）。
- 预审范围：`AGENTS.md`/`CLAUDE.md`、`README.md`、`CONTEXT.md`、`docs/开发状态.md`、`docs/开发记录.md` 最近记录、本规格（§3.4、§6、§10.2、§12）、`app.py`（`_device_provider_factory`、`rescan`、忽略/工作树/外部目录）、`device_status.py`（`measure_workspace`/`measure_repo`）、`relay.scan`、`test_device_integration.py`/`test_device_status.py`/`test_app.py` 相关测试。
- 审查结论（有条件通过，逐条采纳）：
  1. `exclude=None` 为最小 additive API，可把过滤前移至 `relay.scan` 之后、`identity_for`/`measure_repo`/`relay.fetch` 之前，默认行为不变；参数置于关键字参数末尾并在 docstring 说明仅作用于扫描发现的路径、接收 `Path`、scan 错误与返回结构不变。
  2. 线程快照：`ignored` 副本、`worktrees`（转为 tuple）、`extras` 快照与 `skip_path` 闭包均在 `_device_provider_factory` 主线程捕获，后台 provider 不读取 `self.ignored`/`self.worktrees`；所有分支复用同一判定。
  3. 统一排除语义与现有规则一致：`p in ignored` 为精确路径比较（不扩展为父目录递归包含），关联工作树才使用 `p == wt or wt in p.parents`；`extras` 保留 `is_dir`/`linked` 及排序/去重，额外在构造时排除 ignored/worktree。
  4. 测试补齐：全部忽略回退（零 `relay.inspect`、零 `Accounts.identity`、零 `measure_repo`、零 `relay.fetch`，用阻塞 gate 验证无需等待即可完成/关闭）；部分忽略与未扫描/空 rows/repos 回退（先 scan 再过滤，调用顺序为 scan -> 正常仓 identity -> measure_repo -> fetch，忽略仓零调用）；disabled/busy/invalid 的 `fetch=False` 回退（忽略仓零 inspect/identity/measure/fetch，正常仓仍测量且不误报已同步）；ignored extras（fallback 中忽略外部目录零调用，未忽略 extra 正常测量并显示，去重/排序语义保持）。
  5. 规格同步：已更新 §3.4 `measure_workspace` 签名/语义与 §6 本机仓库范围/回退过滤顺序；本节记录取代旧描述，不覆盖历史章节。
  6. 文件边界：仅 `app.py`、`device_status.py`、相关测试与本规格；不改 README/docs/版本/打包/PR #13/main，不构建、不打 tag、不发布；文档收尾仍由后续 Copilot worker 负责。
- 冲突处理：无无法安全判断的阻塞冲突；忽略/工作树语义以现有 `resync`/fallback 过滤为准，未扩大忽略的父目录递归语义；`measure_workspace` 旧调用保持兼容。

### 13.2 第 4 条审查复现（修复前，head `5c53bc5`）

- 只读复现脚本（隔离临时目录、临时 QSettings、本地裸仓、离屏 Qt，不访问真实网络/用户仓库）：窗口扫描根目录含一个仓库后通过 `ignore_project` 忽略该仓，使 `w.rows == {}`、`w.repos == {}`、`w.ignored == {忽略仓}`；保存 enabled 设备状态设置（独立本地裸快照远端）；包装 `Accounts.identity`、`device_status.measure_repo`、`device_status.measure_workspace`、`relay.fetch` 记录调用，并在忽略仓 `relay.fetch` 处等待 `threading.Event` gate。
- 复现证据（当前代码）：provider 刷新进入 fallback 后记录到 `measure_workspace(root, fetch=True)` 被调用；忽略仓路径上 `Accounts.identity`、`measure_repo(path, fetch=True)`、`relay.fetch(path, allow_new=True)` 均被调用；gate 未释放时 provider 线程保持阻塞（`provider blocked on ignored repo fetch without gate release: True`）；provider 完成后 `overview rows for ignored repo: []`，说明是测量/访问完成后才隐藏。确认第 4 条审查成立。

### 13.3 修复逻辑与调用顺序

- `device_status.py`：`measure_workspace(root, *, key="", identity_for=None, now=None, fetch=True, exclude=None)` 新增可选 `exclude` 关键字参数；在 `relay.scan(root)` 发现路径后、调用 `identity_for(path)` 与 `measure_repo(path, chosen, ...)` 之前执行 `if exclude is not None and exclude(path): continue`。排除路径零凭证解析、零 `measure_repo`、零 `relay.fetch`；`relay.scan` 的 `Stop`/`OSError` 错误处理、`WorkspaceMeasurement(repos, errors)` 返回结构、排序顺序与默认 `exclude=None` 行为不变。
- `app.py` `_device_provider_factory`：
  - 主线程快照 `ignored = {Path(p) for p in self.ignored}` 与 `worktrees = tuple(Path(p) for p in self.worktrees)`，定义 `skip_repo(path)`：`path in ignored or any(path == wt or wt in path.parents for wt in worktrees)`（保持既有精确忽略路径比较，仅关联工作树做父路径包含判定，不扩大忽略父目录递归语义）。
  - 现有 `paths` 分支继续先按 `skip_repo` 过滤当前 `self.rows`/`self.repos`，再解析凭证；`extras` 列表构造在既有 `is_dir`/`not linked` 条件外增加 `not skip_repo(Path(p))`，被忽略外部目录不进入 fallback。
  - fallback（`paths` 为空：全部忽略、未扫描/无当前列表、部分忽略且无行等）把 `skip_repo` 快照传入 `measure_workspace(fb_root, identity_for=..., fetch=fetch, exclude=skip_repo)`；`identity_for` 与 `measure_repo` 仅对未排除路径执行；返回后保留防御性过滤，`fb_extras` 循环先 `skip_repo(ext)` 再解析凭证/测量，保留 `seen` 去重与排序顺序。
  - 所有刷新分支（enabled `fetch=True`、disabled / busy_now / invalid 的 `fetch=False`）统一经 `measure_local` 的 `paths` 或 fallback 路径先过滤后凭证/测量/远端；忽略仓零 `inspect`、零 `Accounts.identity`、零 `measure_repo`、零 `relay.fetch`。快照远端自身 `store_key` 身份解析不属于业务仓库访问，保持既有行为。
- 规格同步：§3.4 `measure_workspace` 签名/语义与 §6 本机仓库范围/回退过滤顺序已更新为 `exclude` 参数及先过滤后凭证/测量。

### 13.4 测试覆盖与断言

- `test_device_status.py` 新增 `test_measure_workspace_exclude_filters_before_identity_and_measure`：断言 excluded 路径零 `identity_for`/`measure_repo`/`fetch` 调用、未排除路径正常测量与 fetch、`exclude` 先于 `identity_for` 调用、默认 `exclude=None` 仍测量全部仓库、`relay.scan` 错误仍返回空 repos + 中文错误且不触网。
- `test_device_integration.py` 新增 4 项：
  1. `test_all_ignored_fallback_skips_inspect_identity_measure_fetch`：持久化 ignored 后窗口扫描 rows/repos 为空、全部仓库被忽略，开启状态交换打开总览；用阻塞 gate 包装忽略仓 fetch，断言 provider 在 gate 未释放时仍快速完成（elapsed < 5s、blocked gate 未触发），忽略仓零 `relay.inspect`/`Accounts.identity`/`measure_repo`/`relay.fetch`，`relay.scan` 有执行，总览 `enabled=True`、无本机行/无已同步、横幅含「未上报本机快照」，快照远端无设备文件（未上报空快照）。
  2. `test_partial_ignore_and_unscanned_fallback_filter_before_calls`：已扫描部分忽略窗口只呈现正常仓，忽略仓零 inspect/identity/measure/fetch，正常仓 identity/measure/fetch 且为 `远端实测/已同步`；未扫描/空 rows+repos 的 fallback 场景（blanks root+ignored）断言调用顺序 `scan -> 正常仓 identity -> measure_repo -> fetch`（含正常仓两次 inspect），忽略仓零事件，正常仓仍刷新且总览正确呈现。
  3. `test_fallback_disabled_and_invalid_skip_ignored_before_calls`：未开启（disabled）与启用但配置无效（invalid）的 fallback `fetch=False` 分支，忽略仓零 inspect/identity/measure/fetch，正常仓以 `fetch=False` 测量、来源本机本地且不显示已同步，`relay.fetch` 零调用，中文状态横幅正确。
  4. `test_fallback_ignored_extras_filtered_before_identity_measure_fetch`：fallback 的 extras 分支含被忽略外部目录与两个正常外部目录，忽略 extra 零调用，正常 extras 按排序路径解析凭证/测量/fetch 且无重复，总览显示正常外部仓 `远端实测/已同步`，忽略项不显示。
- 回归确认前三条修复与 `tools/scan_bench.py` 迁移测试保持通过，未弱化既有断言。

### 13.5 验证结果（macOS 26.3 arm64，Python 3.10.20，Git 2.50.1，PySide6 6.10.3）

- `~/.venvs/reporelay/bin/python -m py_compile *.py tools/scan_bench.py`：通过。
- `git -c core.whitespace=cr-at-eol diff --check`：通过。
- 新增定向：`test_measure_workspace_exclude_filters_before_identity_and_measure` 通过（0.398 s）；4 项新增集成测试全部通过（2.702 s）。
- 离屏全量：`QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v` 共 215 项，214 项通过、1 项跳过（`test_windows_updater_script_replaces_files_and_cleans_stale_internal`，Windows 原地替换脚本实测），耗时 213.722 s，OK；正常环境未设置 `GIT_CONFIG_COUNT`/`GIT_CONFIG_PARAMETERS`，日志无 `QThread: Destroyed` 告警；覆盖 0.24.0 三项 P0、0.25.0 多设备/扫描性能与前三/第 4 条审查回归。
- 范围边界：仅修改 `app.py`、`device_status.py`、`test_device_status.py`、`test_device_integration.py` 与本规格；未改 README.md、docs/开发状态.md、docs/开发记录.md、version.py、CONTEXT.md、relay.py、large_files.py、tools/scan_bench.py、scheduled_sync.py、updater.py、build_win.py、.github/workflows/release.yml 及其他规格；未碰 PR #13（仍 `cf6597a`）/main，未合并、未批准、未打 tag、未发布；文档收尾留给后续 Copilot worker，真实在线/实机由独立盲验 worker 负责。

## 14. 第 1/2 轮返工补充：PR #10 第 5/6/7 条审查修复（2026-12-29）

> 注：本节记录第 5/6/7 条修复；Esc/reject/done/accept/hide 与隐藏后 close、状态交换/工作区切换取消规则见 §15（补充本节及 §5/§6 的关闭入口契约）。

### 14.1 代码前增量规格预审（第 5/6/7 条合并）

- 审查来源：环境无 `spawn_teammate`，按 `AGENTS.md` 第 5 节降级为只读子智能体 `spec-reviewer`（Explore，只读，未修改任何文件）；未传入模型覆盖参数，沿用父会话原模型配置（`ccs-claude-syntecdsh--szit/deepseek-v4.1-flash[1m]`）。第 5/6 条预审完成后，因产品经理追加第 7 条审查，向同一 `spec-reviewer` 续发增量预审请求，沿用它已读上下文。
- 预审范围：`AGENTS.md`/`CLAUDE.md`、`README.md`、`CONTEXT.md`、`docs/开发状态.md`、`docs/开发记录.md` 最近记录、本规格（§2.1/§3.2/§3.3/§3.4/§4/§5/§6/§7/§10-§13）、`app.py`、`device_status.py`、`device_ui.py`、`test_device_status.py`、`test_device_integration.py`、`test_device_ui.py`。
- 第 5 条审查结论（多副本聚合，采纳并细化）：
  1. 生成端 `DeviceSnapshot.from_states` 按 `(repo_key, branch)` 分组、保持首次出现顺序；单条保持原规范化；多条按签名 `(status, dirty, dirty_count, ahead, behind, diverged, conflict)` 判断一致/不一致。
  2. 一致时去重为单条，summary 由状态/计数重建（不依赖首次 `state.summary`，避免未知混合文本顺序依赖）；`verified_at` 按 `parse_utc` 解析后的最早值（空值按现有规则补 `stamp`；解析失败保守处理且不产生可用时间），两种聚合均如此。
  3. 不一致时生成 `STATUS_UNKNOWN`、所有 flags/counts 归零、summary 为固定中文常量 `MULTI_COPY_SUMMARY`（不含路径/数量/仓库名）；本机测量/总览保持各本地副本行与 `repo_path`。
  4. 读取端 `from_dict` 仍严格拒绝重复 `key+branch`；仅生成端聚合。`MULTI_COPY_SUMMARY` 仅当 `status == unknown`、`summary` 精确匹配且 flags/counts 全零时保留，其余回落「状态未知」；任意文本/路径绝不回写，JSON 最小化继续检查原始字符串。
  5. 测试补齐：一致/不一致多副本、其他仓库保留、本机两行、第二设备读取、混合偏移时间、一致混合 summary、不同 branch 不聚合、白名单/重复读取拒绝、JSON 无路径与敏感内容。
- 第 6 条审查结论（慢刷新代次与上报副作用，采纳并细化）：
  1. `RefreshGuard(token)` 使用独立锁与 active 标志，worker 只读取 guard 自身状态，不访问 Qt 对象；`cancel()` 幂等。`DeviceStatusView.refresh()` 在非 `_closing` 时统一先推进 `_token`、取消旧 guard，再创建新 guard；无 provider / 工厂异常 / provider 为 None 时取消新 guard（保持既有返回 0 或 token 预期）；`cancel_refresh()`、`set_overview()`、视图/对话框关闭与主窗口关闭均取消 guard。
  2. `provider_factory` 保持旧无参契约：仅当签名参数 `guard` 可按关键字传入（`POSITIONAL_OR_KEYWORD`/`KEYWORD_ONLY`）或存在 `**kwargs` 时传 `guard=`；`POSITIONAL_ONLY` 不传；签名探测失败安全回退无参；普通 `provider`/`load()` 对象不传 guard。
  3. `app.py` 的 `_device_provider_factory(self, guard=None)` 捕获 guard；provider 入口、路径循环每仓前、measure 后、上报前/后检查 `is_current()`；过期代返回中文 skip overview（不含旧本机行），跳过 `report_snapshot` 与远端 collect；未开启/忙碌/无效分支同样在过期时走统一 skip。
  4. `device_status.py` 新增独立 `PUBLISH_STALE`（不复用 `DEVICE_STALE`）与 `PUBLISH_STALE_MESSAGE`；配置/快照格式校验优先，其次在 `report_snapshot` 创建 store 前检查 `is_current`，并传入 `SnapshotStore.publish(..., is_current=...)`；`publish` 取得 store 锁后立即检查（不执行 `_check_key`/`_ensure_bare`），在 fetch 后、commit 后、push 前及重试轮均复核，过期返回 stale 且不写不推；锁内复核与单次串行 push 避免旧代覆盖新代。已开始的 git push 无法撤回，若发生则在锁释放后由后续新代覆盖；规格/测试明确该边界。
  5. 测试补齐：`RefreshGuard` 并发/幂等、factory 签名兼容、`set_overview`/取消/刷新取消 guard、无 provider/工厂异常代次、`report_snapshot`/`publish` 过期零写入零裸仓初始化、fetch/commit 后取消跳过 push、两刷新 gate 交错（B 先上报新状态、A 解除后不覆盖、head 不变、第二设备读新、UI 新结果、调用次数）、取消与主窗口关闭慢刷新不写旧快照且延迟关闭无 QThread 告警、disabled/invalid 过期代。
- 第 7 条审查结论（fetch 后重读本地状态，采纳并细化）：
  1. `measure_repo(fetch=True)` 在 `relay.fetch` 成功后重新 `relay.inspect(path)` 读取 HEAD/当前分支/remote/target/url，并重新 `_dirty_count(path)`；之后所有计算、`_ahead_behind(path, after.head, upstream)`、diverged `merge-base`、`repo_key`/`branch`/dirty/summary/reason 均使用 after 与 after_dirty，不再使用 fetch 前的 `repo.head`/`dirty`。
  2. 身份四字段（`branch/remote/target/url`）显式比较：任一变化时 upstream 可能对应旧分支/远端，返回 `STATUS_UNKNOWN`、使用 after 的最新 `repo_key`/`branch`/`after_dirty`，`ahead/behind/diverged/conflict` 归零并带中文原因；`HEAD` 变化（新提交/amend/reset/unborn）但身份四字段未变时，不一律 unknown，用 after.head 与已有 upstream 重算（ahead/diverged/behind/synced）。
  3. fetch 后重读遇 `MergeConflict` 返回 `STATUS_CONFLICT`（`conflict=True`、最新 dirty、中文原因）；遇 `MergePending` 返回 `STATUS_UNKNOWN` 并保留「合并待提交，请核对后执行 git merge --continue」；遇其他 `Stop`/`OSError` 返回 `STATUS_UNKNOWN` 保留中文诊断（当前分支/远端用 `_local_identity_info` 取最新，dirty 尽力重读）。fetch 失败分支保持 unknown，并重读最新身份/dirty；`verified_at` 仍用起始尝试时间偏保守；`after inspect → after_dirty → _ahead_behind` 非原子残余窗口记录在规格中（不再退回 fetch 前值）。
  4. 与忽略过滤（§13）、多副本聚合、RefreshGuard 上报保护无冲突；`record_repo_calls` 额外 inspect 调用不影响其成员断言，§13.4 中“正常仓两次 inspect”描述由本节更新（实现为 fetch 前后各一次 inspect + 可能 dirty 重读）。
  5. 测试补齐：可控 gate 包装 `relay.fetch`：修改已跟踪文件→`dirty=True/dirty_count=1` 非 synced；创建本地提交→`STATUS_AHEAD`/`ahead=1`；切换分支/改 remote/改 target→unknown、最新 branch/repo_key、旧 ahead/behind 不残留；冲突/MergePending/index.lock→对应状态与中文原因；fetch 失败后本地变化仍 unknown；无变化→synced；本地提交+远端前进→diverged；report_snapshot/第二设备读取中变化仓库不为 synced、其他仓库仍 synced。
- 冲突处理：无无法安全判断的阻塞冲突；历史段落中旧 provider 流程/取消仅忽略 UI/关闭等待等描述由 §14.5 起的新实现取代，本次同步更新 §2.1/§3.3/§3.4/§4/§5/§6/§7 的现行契约。
- 文件边界：仅 `app.py`、`device_status.py`、`device_ui.py`、相关测试与本规格；不改 README/docs/版本/打包/其他规格，不碰 PR #13/main，不构建、不打 tag、不发布。

### 14.2 第 5/6/7 条审查复现证据（修复前，head `9883b9a`）

- 第 5 条（多副本导致整份快照失效）：隔离临时裸仓 + 两个 main 分支独立克隆（repoA/repoB 同远端同分支，均 synced）测得两条状态 `repo_key` 相同、`branch=main`、`status=synced`；调用 `report_snapshot` 返回 `ok=False, state=invalid, message="设备快照设置无效：快照包含重复的仓库键与分支：remote-sha256:… / main"`；快照远端 `for-each-ref` 为空，整份设备快照（含其他仓库）均未上报。
- 第 6 条（慢刷新旧代倒序覆盖新快照）：窗口含 repoA/repoB（两个不同远端以保证快照有效）并开启状态交换；包装 `device_status.measure_repo`，首次刷新 A 在测量 repoA 得到旧 synced 后阻塞于 gate；期间修改 repoA、repoB 工作区为 dirty；触发刷新 B，B 先完成并上报（view 显示两行 dirty，`report_snapshot` 调用 1 次成功）；释放 A 后 A 又调用 `report_snapshot` 1 次（累计 2 次成功），最终快照 repoA 回退为旧 `synced/dirty=false`、repoB 为 `dirty`，快照远端 head 发生倒序变更（本应保持 B 的新快照）。
- 第 7 条（fetch 后未重读本地状态）：包装 `relay.fetch` 为可控 gate（先执行真实本地 fetch，再等待 gate），在 gate 期间分别修改已跟踪文件、创建本地提交、切换新分支；修复前三种场景 `measure_repo()` 全部返回 `status=synced, dirty=False, dirty_count=0, ahead=0, branch=main, summary="与远端一致，本地干净"`，确认可能发布错误的已同步状态。

### 14.3 实现摘要

- `device_status.py`：
  - 新增 `PUBLISH_STALE = "stale_refresh"`、`PUBLISH_STALE_MESSAGE = "刷新已过期或已取消，已跳过旧快照上报（未写入旧状态）"`、`MULTI_COPY_SUMMARY = "同仓库同分支存在多个本地副本且状态不一致，状态未知"`。
  - `DeviceSnapshot.from_states` 按 `(repo_key, branch)` 分组并保持首次顺序：单条保持原规范化；多条副本签名 `(status, dirty, dirty_count, ahead, behind, diverged, conflict)` 全一致时去重单条，`summary` 由规范状态重建（不取首次 `state.summary`），`verified_at` 按 `parse_utc` 取 UTC 最早值；不一致时聚合为 `STATUS_UNKNOWN`、flags/counts 全零、固定 `MULTI_COPY_SUMMARY`，`verified_at` 同样取 UTC 最早值。读取端 `from_dict` 仍拒绝重复 `key+branch`；`snapshot_summary` 仅对 `unknown` 且 flags/counts 全零且 `summary == MULTI_COPY_SUMMARY` 保留固定提示，`_repo_state_from_snapshot_dict` 按此重建 summary，任意文本/路径回落「状态未知」。
  - `SnapshotStore.publish(..., *, is_current=None)`：取得 store 锁后立即检查（早于 `_check_key`/`_ensure_bare`），并在每轮 fetch 前/后、commit 后、push 前复核；过期返回 `PUBLISH_STALE` 且不写不推。`report_snapshot(..., is_current=None)` 在未开启/配置/快照格式校验之后、创建 store 之前检查 `is_current`；默认 `None` 兼容既有调用与行为。
  - `measure_repo(fetch=True)`：fetch 成功后重新 `relay.inspect(path)` 并重新 `_dirty_count(path)`；之后所有计算与字段使用 `after`/`after_dirty`。`branch/remote/target/url` 任一变化（或 fetch 后重读失败）返回 `STATUS_UNKNOWN`，使用最新身份/分支/计数、旧 ahead/behind/diverged/conflict 归零并带中文原因；HEAD 或工作区变化但身份未变时用 fetch 后最新状态重算（修改已跟踪文件→dirty、创建本地提交→ahead、本地提交+远端前进→diverged、无变化→synced）；fetch 后重读遇 `MergeConflict`→`conflict`、`MergePending`→`unknown`+「合并待提交」、其他 `Stop`/`OSError`→`unknown`+中文诊断；fetch 失败保持 `unknown` 并重读最新身份/dirty。
- `device_ui.py`：新增线程安全 `RefreshGuard(token)`（`cancel()` 幂等、`is_current()` 加锁读取）；`DeviceStatusView.refresh()` 统一先推进令牌并取消旧 guard，再创建新 guard；无 provider / 工厂异常 / provider 为 None 时取消新 guard；`cancel_refresh()`、`set_overview()`、视图/对话框关闭与主窗口关闭均取消 guard；`_create_provider` 仅在 `provider_factory` 签名可接收关键字 `guard` 或 `**kwargs` 时传 `guard=`，无参/仅位置/签名探测失败回退无参调用。
- `app.py`：`_device_provider_factory(self, guard=None)` 捕获 guard 并提供 `is_current()` 与中文 skip overview；provider 入口、paths/extras 每仓前、measure 后、上报前/后检查；过期代跳过 `report_snapshot` 与远端 collect，未开启/忙碌/无效分支同样在过期时返回中文 skip overview；`report_snapshot` 返回 `PUBLISH_STALE` 时同样中断后续 collect。
- 规格与历史标注：更新 §2.1、§3.3、§3.4、§4、§5、§6 现行契约（§7 测试项补充见下）；§10.2、§11.2、§12、§13 顶部加注由 §12/§14 修订取代旧描述。

### 14.4 新增/扩展测试

- `test_device_status.py`：
  - `test_duplicate_repo_branch_consistent_clones_aggregate_snapshot`：两个同远端同分支 synced 克隆 + 其他仓库生成单条聚合快照且不 invalid；混合偏移 `verified_at` 取 UTC 最早；一致多副本 summary 由状态重建；不同 branch 不聚合；生成端不抛重复错而读取端 `from_dict` 重复仍拒绝；发布成功、原始 JSON 无路径/副本名/文件内容、其他仓库保留、本机 overview 保留两行副本、第二设备读到聚合 synced 行。
  - `test_duplicate_repo_branch_inconsistent_clones_aggregate_unknown`：一脏一净副本聚合为 `unknown`、flags/counts 全零、固定 `MULTI_COPY_SUMMARY`；任意文本/非零 flags 的未知 summary 回落「状态未知」；合法多副本摘要 roundtrip 保留；发布成功且其他仓库正常、本机保留两行、第二设备读到 unknown 与中文不一致提示、不显示已同步。
  - `test_report_snapshot_and_publish_skip_when_not_current`：`is_current=False` 的 `report_snapshot` 返回 `PUBLISH_STALE`、零写入、不创建 store；首次检查通过锁内复核失败时不执行任何 Git 操作；`publish` 在 fetch 后/commit-tree 后取消均跳过 push、远端 refs 为空。
  - `test_measure_repo_rechecks_state_after_fetch`：可控 gate 包装 fetch 覆盖无变化→synced、编辑已跟踪文件→dirty/dirty_count=1、本地提交→ahead=1、切换分支/修改 origin URL→unknown（最新 branch/repo_key、旧 ahead/behind 归零、不泄露路径）、冲突→conflict、MergePending→unknown+「合并待提交」、index.lock→unknown+中文诊断、fetch 失败期间修改→unknown 且 dirty 最新、本地提交+远端前进→diverged；`report_snapshot` 与第二设备读取中变化仓库为 dirty（非 synced），另一仓库仍 synced。
- `test_device_ui.py`：
  - `test_refresh_guard_and_factory_guard_contract`：`RefreshGuard` 取消幂等与并发读取；新刷新取消旧 guard、`set_overview`/`cancel_refresh` 取消 guard；支持 `guard` 关键字工厂、`**kwargs` 工厂收到 guard、仅位置参数工厂不传、无参工厂与签名探测失败回退无参；工厂异常取消新 guard；无 provider 时 refresh 推进令牌返回 0。
- `test_device_integration.py`：
  - `test_duplicate_clones_and_external_clone_keep_local_rows_and_aggregate_snapshot`：根目录克隆 + 外部目录克隆同远端同分支；本机总览保留两行与路径；快照聚合单条 synced 且无路径/名称；第二设备读到聚合行；一个副本变脏后总览仍两行、快照聚合 unknown + `MULTI_COPY_SUMMARY`。
  - `test_slow_refresh_interleaving_does_not_overwrite_newer_snapshot`：A 测到旧状态后 gate 阻塞，文件变更后 B 刷新先上报新 dirty 快照（report 1 次、head 变化）；释放 A 后 `report_snapshot` 仍仅 1 次、快照 head 不变、最终快照两仓均 dirty、第二设备读到新状态、UI 保持 B 新结果。
  - `test_cancel_and_close_slow_refresh_skip_stale_snapshot_write`：`cancel_refresh()` 后释放慢刷新，`report_snapshot` 零调用、快照 head 不变；主窗口关闭期间慢刷新被取消并延迟关闭（保留 `_close_pending` 与运行线程），释放后主窗口与对话框安全关闭、零上报、head 不变、无 QThread 告警。
  - `test_stale_guard_provider_returns_skip_without_measure_or_report`：直接以失效 guard 构造 provider，不测量工作区/仓库、不 fetch、不上报，返回无本机行的中文 skip overview。

### 14.5 验证结果（macOS 26.3 arm64，Python 3.10.20，Git 2.50.1，PySide6 6.10.3）

- `~/.venvs/reporelay/bin/python -m py_compile *.py tools/scan_bench.py`：通过。
- `git -c core.whitespace=cr-at-eol diff --check`：通过。
- 定向：新增核心测试 4 项全部通过（3.940 s）；`test_refresh_guard_and_factory_guard_contract` 通过（0.178 s）；新增 4 项集成测试全部通过（3.404 s）。
- 离屏全量：`QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v` 共 224 项，223 项通过、1 项跳过（`test_windows_updater_script_replaces_files_and_cleans_stale_internal`，Windows 原地替换脚本实测），耗时 220.822 s，OK；正常环境未设置 `GIT_CONFIG_COUNT`/`GIT_CONFIG_PARAMETERS`，日志无 `QThread: Destroyed` 告警；覆盖 0.24.0 三项 P0、0.25.0 多设备/扫描性能、第 1-4 条与第 5/6/7 条审查回归，未弱化既有断言。
- 范围边界：仅修改 `app.py`、`device_status.py`、`device_ui.py`、`test_device_status.py`、`test_device_ui.py`、`test_device_integration.py` 与本规格；未改 README.md、docs/开发状态.md、docs/开发记录.md、version.py、CONTEXT.md、relay.py、large_files.py、tools/scan_bench.py、scheduled_sync.py、updater.py、build_win.py、.github/workflows/release.yml 及其他规格；未碰 PR #13（保持 `cf6597a`）/main，未合并、未批准、未打 tag、未发布；文档收尾留给后续 Copilot worker，真实在线/实机由独立盲验 worker 负责。
- 残余边界：`measure_repo` 的 fetch 后 `inspect → dirty → _ahead_behind` 非原子，期间再次变化仍存在极小竞态窗口（使用 fetch 后最新值，不退回 fetch 前值）；已开始的 `git push` 无法撤回，若取消发生在最后一次检查与 push 之间可能完成该次旧推送，但锁内后续新代或重试可覆盖，测试覆盖取消在 fetch/commit 后及 app 测量后拦截路径。

## 15. 第 1 轮返工 2/2：PR #10 第 8 条审查（Esc/reject 绕过取消与延迟关闭）与综合查漏（2026-12-29）

### 15.1 代码前增量规格预审

- 审查来源：环境无 `spawn_teammate`，按 `AGENTS.md` 第 5 节降级为只读子智能体 `spec-reviewer`（Explore，只读，未修改任何文件）；未传入模型覆盖参数，沿用父会话原模型配置（`ccs-claude-syntecdsh--szit/deepseek-v4.1-flash[1m]`）。
- 预审范围：`AGENTS.md`/`CLAUDE.md`、`README.md`、`CONTEXT.md`、`docs/开发状态.md`、`docs/开发记录.md` 最近记录、本规格（§5/§6/§12/§13/§14 及历史段落）、`device_ui.py`、`app.py`、`device_status.py`（确认 guard/上报机制无需改动）、`test_device_ui.py`、`test_device_integration.py`。
- 审查结论（有条件通过，逐条采纳）：
  1. 预审在 PySide6 6.10.3 实测关闭调用链：可见 `QDialog.close()` 会进入 `closeEvent()`，默认 `super().closeEvent()` 会调用 `reject()`→`done()`→`hideEvent()`；`reject()`/Esc 后已隐藏的 `QDialog.close()` 返回 True 且**不触发** `closeEvent()`（第 8 条根因）；`hide()` 后的 `QDialog.close()` 与隐藏的 `QWidget.close()` 会触发 `closeEvent()`。因此必须重写 `close()`，不能只依赖 `closeEvent()`；`DeviceStatusView.close()` 不必额外重写（隐藏 QWidget close 已触发其 `closeEvent`），避免与对话框 `_close_pending` 双状态冲突。
  2. 统一 `DeviceStatusDialog._prepare_close()`（内部 `cancel_refresh(wait_close=True)`）：调用 `view.cancel_refresh()` 取消 guard/令牌/在途结果；若仍有未收尾 worker 则 `_close_pending=True`、`view.begin_close_wait()`（中文等待提示、刷新禁用、不隐藏）返回 False，否则重置 `_close_pending`/`view.end_close_wait()` 返回 True。`closeEvent`/`close`/`reject`/`done`/`accept`/`keyPressEvent`（Esc 显式 `reject()`）全部路由到它；pending 分支在 `super()` 前直接 `ignore`/`return`，不发射 `rejected`/`finished`、不隐藏；多次进入保持幂等，正常关闭只发射一次结束信号。`close()` 在 False 时返回 False 且不调用 `super().close()`，确保隐藏对话框 `close()` 也取消/等待。
  3. `hideEvent` 只取消 guard（`view.cancel_refresh()`），不设置 `_close_pending`、不自动关闭；隐藏后 worker 结束丢弃结果且对话框保持隐藏（除非后续显式 close 或 app 标记等待关闭）。`DeviceStatusDialog` 与 `DeviceStatusView` 的 `hideEvent` 均调用 `view.cancel_refresh()`；`hide()+close()` 则由 `close()` 设置 pending 并在 idle 后收尾。
  4. `app.py:_refresh_device_status_if_open()` 显式判断 `is_loading or has_pending_workers or dlg._close_pending or view._closing`（不能仅用 `is_loading`，cancel/hide 会清 pending_token 但 `_workers` 仍在）：隐藏且有在途/挂起时 `cancel_refresh(wait_close=True)` 设置等待关闭、不新刷新；可见且处于关闭挂起时不调用 `refresh()`；主窗口忙碌时只取消在途 guard（`wait_close=False`）不启新刷新；可见、不忙、无挂起时走 `view.refresh()`（内部取消旧 guard）；隐藏且无在途保持不自动刷新。
  5. `app.py:invalidate()` 在 `scan_token` 早退之前取消设备在途刷新（隐藏对话框时 `wait_close=True`，可见时取消 guard 保持对话框供后续刷新），避免切换工作区/重扫期间旧 provider 继续测量与上报；旧展示保留到新扫描 `finish()` 触发刷新。
  6. 主窗口延迟关闭期间再次 `open_device_status()`/`reopen()`：在 `open_device_status()` 清除 `Window._close_after_device_refresh`，避免新刷新 idle 后意外关闭主窗口；新增集成测试覆盖。
  7. 规格：追加 §15 并更新 §5/§6 当前关闭/隐藏/取消与设置/工作区切换契约；§10.2/§11.2/§12/§13/§14 注记由 §15 补充；`scan-performance.md` §1 第 73 行 docs 收尾边界措辞改为历史阶段说明（不改其他章节及 `test_scan_performance.py` 依赖文本）。
- 冲突处理：无无法安全判断的阻塞冲突；保留 §14 残余边界（已开始 git push、Git 子进程不中断、无 guard 自定义 provider、直接销毁对话框等），并在 §15 补充隐藏/延迟关闭边界。
- 文件边界：仅 `device_ui.py`、`app.py`、`test_device_ui.py`、`test_device_integration.py`、本规格与 `scan-performance.md` 该处措辞；不改 `device_status.py` 逻辑、README/docs/版本/构建/工作流/其他规格，不碰 PR #13/main，不构建、不打 tag、不发布。

### 15.2 第 8 条审查复现证据（修复前，head `cc6f64f`）

- 复现场景（隔离临时目录/本地裸仓/临时 QSettings/离屏 Qt，不访问真实网络）：窗口含 repoA 并开启设备状态交换（独立本地裸快照远端），打开总览等待初始 synced 上报；写入 dirty 文件后包装 `device_status.measure_repo` 使刷新 A 测得 dirty 后阻塞于 gate；删除 dirty 文件恢复工作区干净；分别执行 Esc 与 Esc 后再关闭主窗口。
- 复现输出（仅按 Esc）：`QTest.keyClick(dlg, Qt.Key_Escape)` 后 `dialog_visible=False, view_visible=False, _close_pending=False, guard_current=True, has_pending=True, banner=快照远端暂无其他设备快照（仅本机快照），其他设备状态未知`；释放 gate 后 `report_calls=[(True,'ok','设备快照已上报')]`、`head_changed=True`、远端快照 `status=dirty`、隐藏对话框 `overview` 仍为 `repoA/dirty`。
- 复现输出（Esc 后关闭主窗口）：Esc 后 `visible=False, guard=True, pending=True`；`w.close()` 后 `window_visible=True, _close_after_device_refresh=True, dlg_close_pending=False, guard_current=True, has_pending=True`；释放后仍 `reports=[(True,'ok')]`、`head_changed=True`、远端 `status=dirty`，随后窗口才关闭。
- 对照点击「关闭」按钮路径（第 3 条修复）：`guard=False`、对话框保持可见、`_close_pending=True`、等待横幅；释放后 report=0、head 不变、自动关闭。确认第 8 条根因：`DeviceStatusDialog` 仅重写 `closeEvent()`，Esc 默认走 `reject()`/`done()` 隐藏且绕过取消；隐藏对话框 `close()` 也不触发 `closeEvent()`。

### 15.3 统一关闭路径、综合查漏与实现

- `device_ui.py`：
  - `DeviceStatusDialog` 新增 `cancel_refresh(wait_close=False)` 与 `_prepare_close()`（= `cancel_refresh(wait_close=True)`）：调用 `view.cancel_refresh()` 取消 guard/令牌/在途结果；仍有 `has_pending_workers` 时设置 `_close_pending=True`、`view.begin_close_wait()`（中文等待提示、刷新禁用、保持可见/隐藏状态）返回 False，否则重置 `_close_pending=False`、`view.end_close_wait()` 返回 True。
  - 统一路由：`closeEvent`（False `event.ignore()`）、`close()`（False 直接返回 False 不调用 `super().close()`，覆盖隐藏对话框/已隐藏 reject 后 close）、`reject()`、`done(result)`、`accept()`（False 不隐藏、不发信号）、`keyPressEvent`（Esc 显式调用 `reject()` 并 accept）；`hideEvent` 只调用 `view.cancel_refresh()` 取消 guard，不设 `_close_pending`、不自动关闭。`_prepare_close` 幂等，多次进入不产生递归/重复隐藏；pending 时 `rejected`/`finished` 不发射，正常收尾最多一次。
  - `DeviceStatusView.hideEvent` 调用 `cancel_refresh()`，直接隐藏视图也取消 guard；保留既有 `closeEvent` 与延迟关闭逻辑，不额外重写 `view.close()` 以免与对话框双状态冲突。
- `app.py`：
  - `_refresh_device_status_if_open()`：判断 `is_loading or has_pending_workers or dlg._close_pending or view._closing`。隐藏且有在途/挂起 -> `dlg.cancel_refresh(wait_close=True)`（设等待关闭、不新刷新）；可见且处于关闭挂起 -> `cancel_refresh(wait_close=True)` 不启动新刷新；主窗口忙碌 -> `cancel_refresh(wait_close=False)` 仅取消 guard；可见、不忙、无挂起 -> `view.refresh()`（新刷新自身取消旧 guard）；隐藏且无在途保持不自动刷新。
  - `invalidate()` 在 `scan_token` 早退之前检查设备对话框，存在在途/挂起时 `dlg.cancel_refresh(wait_close=not dlg.isVisible())`，防止切换工作区/重扫期间旧 provider 继续测量并上报；旧展示保留到新扫描 `finish()` 的刷新。
  - `open_device_status()` 在重开/新建前清除 `Window._close_after_device_refresh`，避免主窗口延迟关闭期间用户重开总览后，新刷新 idle 又意外关闭主窗口。
  - `Window.closeEvent()` 继续在设备刷新未收尾时调用 `dlg.close()`（现在覆盖隐藏/可见、close/reject/done/accept 路径）、设置 `_close_after_device_refresh` 并 `ignore()`；`_device_view_idle()` 在线程空闲后 `QTimer.singleShot(0, self.close)` 重试完整关闭。
- 综合查漏结果：除 Esc/reject/done/accept 与隐藏 close 外，另确认并修复/覆盖：隐藏对话框 `dlg.hide()` 后 worker 结束丢弃结果且不自动关闭（hide-only）；隐藏后 close 进入等待收尾；隐藏+在途刷新时设置保存/`_refresh_device_status_if_open` 取消 guard 并等待收尾；可见+主窗口忙碌+在途刷新时只取消 guard 不启动新刷新；切换工作区/`invalidate` 取消旧工作区刷新且不阻断开新扫描后刷新新工作区；主窗口延迟关闭期间重开总览清除延迟标志并启动新刷新（旧 worker 释放后不覆盖新结果）；无 worker 残留 guard 时 Esc/close 也取消 guard；`device_status.py` 的 `RefreshGuard` 锁内 `is_current` 复核无需改动，继续阻断过期上报写入。

### 15.4 新增/扩展测试

- `test_device_ui.py`：
  - `test_dialog_close_paths_cancel_refresh_and_delay_close`：逐一覆盖 Esc（`QTest.keyClick`）、`reject()`、`done(0)`、`accept()`、`close()`、直接 `QCloseEvent`；断言 guard 取消、对话框保持可见、`_close_pending`/`view._closing`、横幅为 `CLOSE_WAIT_HINT`、刷新按钮禁用、pending 期间不发射 `rejected`/`finished`、事件循环心跳响应、释放后自动关闭且 pending 复位、正常收尾信号最多一次；另验无 worker 残留 guard 时 `close()`/Esc 取消 guard 并隐藏、可再 show/refresh。
  - `test_dialog_hide_only_cancels_guard_without_auto_close_and_hidden_close_waits`：`hide()` 只取消 guard/令牌，worker 释放后结果丢弃、对话框保持隐藏且不自动关闭；`hide()` 后 `close()` 设 `_close_pending`/`_closing`，释放后安全收尾并隐藏。
- `test_device_integration.py`：
  - `test_esc_cancels_slow_refresh_no_stale_snapshot_and_reopen_works`：慢刷新测到 dirty 后清空工作区按 Esc，断言对话框保持可见/等待提示/guard 取消/UI 心跳、释放后自动关闭、`report_snapshot` 0 次、快照远端 head 不变、第二设备读取仍为 synced；随后 `device_status_action.trigger()` 重开正常刷新并上报，第二设备读到 synced；无 worker 时 Esc 正常隐藏并取消 guard。
  - `test_esc_and_hidden_window_close_cancel_without_stale_write`：覆盖 Esc 后 `w.close()` 与 `dlg.hide()` 后 `w.close()` 两种模式；断言对话框/窗口延迟关闭、`_close_after_device_refresh`/`_close_pending` 复位、guard 取消、事件循环心跳、释放后两窗口安全关闭、report 0、head 不变、第二设备仍读 synced。
  - `test_disable_exchange_refresh_cancels_inflight_and_reenable_works`：刷新在途时保存设置关闭状态交换并调用 `_refresh_device_status_if_open()`，旧 guard 取消、新 disabled 刷新不写快照、释放后 report 0/head 不变/第二设备 synced；重新启用后刷新正常上报、第二设备读到 synced。
  - `test_refresh_device_status_hidden_and_busy_branches_cancel_inflight`：隐藏对话框+在途刷新+关闭交换时设置 pending/等待关闭、guard 取消、release 后 report 0/head 不变/第二设备 synced；可见+主窗口忙碌+在途刷新时只取消 guard、不启动新刷新、不写快照，解除 busy 后刷新 disabled 正常生效。
  - `test_workspace_change_invalidate_cancels_refresh_and_refreshes_new_root`：工作区切换（`folder.setText` 触发 `invalidate()`）取消在途刷新、guard 取消、release 后旧工作区 report 0/head 不变/第二设备仍读 synced；随后 `rescan()` 新工作区并刷新上报，第二设备读到新工作区仓库 synced。
  - `test_reopen_during_pending_close_keeps_window_open_and_starts_new_refresh`：Esc 进入 pending 后 `w.close()` 延迟关闭，再 `device_status_action.trigger()` 重开清除 `_close_after_device_refresh`、取消旧挂起、新 guard/新刷新正常上报；释放旧 worker 后主窗口与对话框保持可见（不被旧 flag 意外关闭）、旧结果不覆盖、第二设备读 synced；最后正常 Esc/关闭窗口。
- 既有第 1-7 条与 0.24/0.25 测试断言全部保留，未弱化；完整用例覆盖见全量回归。

### 15.5 验证结果（macOS 26.3 arm64，Python 3.10.20，Git 2.50.1，PySide6 6.10.3）

- `~/.venvs/reporelay/bin/python -m py_compile *.py tools/scan_bench.py`：通过。
- `git -c core.whitespace=cr-at-eol diff --check`：通过。
- 定向：新增 UI 关闭路径/隐藏测试全部通过（约 0.4 s）；新增 6 项集成测试全部通过（定向约 6 s）。
- 离屏全量：`QT_QPA_PLATFORM=offscreen ~/.venvs/reporelay/bin/python -m unittest -v` 共 232 项，231 项通过、1 项跳过（`test_windows_updater_script_replaces_files_and_cleans_stale_internal`，Windows 原地替换脚本实测），耗时 241.124 s，OK；正常环境未设置 `GIT_CONFIG_COUNT`/`GIT_CONFIG_PARAMETERS`，日志无 `QThread: Destroyed` 告警；覆盖 0.24.0 三项 P0、0.25.0 多设备/扫描性能、第 1-7 条与第 8 条审查回归，未弱化既有断言。未重跑基准（未改扫描/基准代码）。
- 范围边界：仅修改 `device_ui.py`、`app.py`、`test_device_ui.py`、`test_device_integration.py`、本规格与 `scan-performance.md` §1 历史措辞；未改 `device_status.py` 逻辑、README.md、docs/开发状态.md、docs/开发记录.md、version.py、CONTEXT.md、relay.py、large_files.py、tools/scan_bench.py、scheduled_sync.py、updater.py、build_win.py、.github/workflows/release.yml 及其他规格；未碰 PR #13（保持 `cf6597a`）/main，未合并、未批准、未打 tag、未发布；文档收尾留给后续 Copilot worker，真实在线/实机/最终盲验由后续独立 worker 负责。
- 残余边界：`hide()` 仅取消 guard/令牌、不自动关闭且不中断已开始的测量/Git 子进程，worker 结束后结果被丢弃；已开始的 `git push` 不可撤回（同 §14）；直接销毁/删除父窗口而不经 close 事件、或使用不接收 guard 的自定义 provider 时仍不具备代次上报保护；这些场景不在第 8 条关闭入口范围内，已在规格注明。


## 16. 与 0.26.0 定时自动同步的互斥衔接（2026-12-29）

- 合并 main `6e4c491` 后补齐跨功能互斥：`Window._scheduled_manual_busy_reason()` 在设备总览 `is_loading`/`has_pending_workers` 为真时返回中文原因“多设备状态总览正在刷新”，定时 tick 跳过并消费槽位不并发；`Window._device_busy()` 纳入 `scheduled_engine.is_busy()`，定时租约活跃时打开总览/设置/进入预览给出中文拒绝提示，设备 provider 的 `busy_now` 为真时按既有逻辑仅本机/不上报，避免与定时 fetch/push 并发。
- 关闭联动：主窗口 `closeEvent` 在定时空闲且无 scheduled 线程后进入设备延迟关闭分支时暂停 `scheduled_tick_timer`，避免等待设备后台刷新期间定时器再触发抢占关闭；若用户在延迟期间重新打开总览取消延迟关闭，则恢复定时器（已停止的引擎除外）；空闲接受关闭时保持既有关闭清理。
- 验证：`test_scheduled_integration.ScheduledEndToEndTests.test_device_refresh_mutex_and_delayed_close_timer_pause` 覆盖设备刷新中 tick 跳过中文原因、定时租约活跃拒绝打开总览/设置、延迟关闭暂停与重开恢复定时器、空闲关闭停止引擎；main 的 `test_device_integration`/`test_device_ui`/`test_device_status` 全量回归继续通过（总全量见 `scheduled-sync.md` §12.4）。未修改 `device_ui.py`/`device_status.py` 逻辑；直接回调 `DeviceStatusView.refresh()` 期间仍由 provider 工厂快照的 `busy_now` 降级保护。
