# RepoRelay 多账号双授权（SSH 密钥 + GitHub CLI `gh`）规格

2026-12-23 · 目标版本 0.23.0 · 状态：已实现并离线回归；真实凭证交互与 Windows 待验

## 1. 背景与目标

用户多电脑同步 GitHub 仓库时，核心需求是“拥有可用的同步授权”，而不是强绑定 SSH 私钥。同时，中国大陆网络环境下 HTTPS 访问 GitHub 偶发不稳定而 SSH 可用（或反之），因此同一个 GitHub 账号需要支持：
1. **SSH 密钥授权**（沿用现有官方主机指纹与隔离私钥机制）；
2. **GitHub CLI（`gh`）登录授权**（无需配置 SSH 私钥即可同步、克隆、推拉与建仓）；
3. **两者同时存在**：同一账号既可配 SSH 密钥又可登录 `gh`，默认优先 SSH（适配国内网络），并允许按账号在「管理账号」中切换为「优先 `gh` (HTTPS)」，不静默降级。

此外，将原有「密钥配置向导」升级为「账号授权向导」，在软件内直接支持检测/导入已有 `gh` 登录、发起 `gh` 网页设备码登录、以及一键安装缺失的 `gh` CLI，验证通过后自动记录到本机账号列表。

## 2. 账号数据模型与兼容性（`accounts.py`）

1. **持久化格式（向后兼容 `accounts_v1`）**：
   ```json
   {
     "keys": {"alice": "/path/to/id_ed25519"},
     "gh": ["alice", "bob"],
     "prefer": {"alice": "ssh"},
     "pins": {"<sha256>": "alice"},
     "removed": []
   }
   ```
   - `self.keys: dict[str, str]` 保持仅存已绑定 SSH 私钥的账号映射，完全兼容既有配置与测试。
   - `self.gh: set[str]` 记录已授权 `gh` 登录的小写 GitHub 登录名。
   - `self.prefer: dict[str, str]` 记录双授权账号的传输偏好（`"ssh"` 或 `"gh"`，默认 `"ssh"`）。
   - 不持久化任何 `gh` token、私钥正文或密码。
2. **核心方法**：
   - `logins` 属性：返回 `keys` 与 `gh` 的有序去重并集（保留 `keys` 顺序后接仅 `gh` 账号排序）。
   - `transport(login)`：同时有 SSH 与 `gh` 时返回 `self.prefer.get(login, "ssh")`；仅 SSH 返回 `"ssh"`；仅 `gh` 返回 `"gh"`；均无返回 `""`。
   - `add_verified(login, filename)`：沿用原 SSH 绑定逻辑，不清除同一账号已有的 `gh` 授权。
   - `add_verified_gh(login)`：校验合法 GitHub 登录名后加入 `self.gh`、移出 `self.removed` 并保存，不改动同一账号已有的 SSH 私钥。
   - `replace(rows)`：兼容既有 2 元组 `(login, filename)`，同时支持 3/4 元组 `(login, filename, gh_enabled[, prefer])`：
     - 同一行既无私钥又未勾选 `gh` 且登录名非空时拒绝并提示“至少配置 SSH 私钥或启用 gh 登录之一”。
     - 启用 `gh` 时允许 `filename` 留空；填写了 `filename` 时仍执行原有私钥有效性、非 `.pub` 及跨账号去重校验。
     - `prefer` 仅接受 `"ssh"` / `"gh"`（非法值回退 `"ssh"`）。
   - `identity(path, url, selection=None)`：当 `login` 存在于 `keys` 或 `gh` 中时，返回带 `gh=(login in self.gh)` 与 `transport=self.transport(login)` 的 `Identity`。
   - `options(path, url)`：列出全部 `self.logins`；仅 SSH 沿用原显示名 `login`，仅 `gh` 显示 `login (gh)`，双授权显示 `login (SSH+gh)`。

## 3. Git 传输与 `gh` 凭证隔离（`relay.py`、`github_projects.py`）

1. **`Identity` 扩展（`relay.py`）**：
   - 新增默认字段 `gh: bool = False`、`transport: str = "ssh"`（向后兼容既有位置参数调用）。
   - `effective_transport` 属性：
     - 有 `login` 时：若 `transport == "gh"` 且 `gh` 为真则返回 `"gh"`；否则若 `filename` 非空返回 `"ssh"`；否则若 `gh` 为真返回 `"gh"`；否则返回 `""`。
     - 无 `login`（默认凭证）时返回 `"ssh"`。
   - `label` 属性：未配置（有 `login` 且无 `filename` 且无 `gh`）返回 `"待指定 · " + login`；仅 `gh` 返回 `f"{login} (gh)"`；双授权返回 `f"{login} ({'gh' if effective_transport == 'gh' else 'SSH'})"`；仅 SSH 保持 `login`。
   - `check()`：未配置抛 `Stop`；`effective_transport == "ssh"` 时校验私钥存在且非 `.pub`；`effective_transport == "gh"` 时不要求私钥文件存在。
2. **`run()` 的 `gh` HTTPS 传输路径（`relay.py`）**：
   - 当 `isinstance(key, Identity)` 且 `key.login` 且 `key.effective_transport == "gh"`：
     - 若非标准 GitHub 远端（`not key.github`），抛出明确 `Stop("gh 登录凭证仅适用于标准 github.com 仓库")`（仅在网络类 Git 命令需要凭证时或按 `key.github` 判定——注意 `inspect` / `add` / `commit` 等本地命令不传 `key`，只有 `fetch` / `push` / `ls-remote` / `clone` 传 `key`）。
     - 通过 `github_projects.token_for(key.login)` 获取该账号的 `gh` token（子进程清理继承的 `GH_TOKEN`/`GITHUB_TOKEN`，调用 `gh auth token --hostname github.com --user <login>`）。
     - 将 `env["GH_TOKEN"] = token` 仅注入本次 `git` 子进程环境，绝不写入命令行参数、Git 配置或磁盘；异常错误文本中额外脱敏该 `token` 防止泄露。
     - 通过 Git 临时 `-c` 参数隔离凭证助手与协议（不修改 `.git/config` 中的 `remote.origin.url`）：
       - `-c credential.helper=`（清空系统/全局助手如 GCM/osxkeychain，防止串号）
       - `-c credential.https://github.com.helper=!<quoted_gh> auth git-credential`（兼容自定义 `gh` 安装路径）
       - `-c url.https://github.com/.insteadOf=git@github.com:`
       - `-c url.https://github.com/.insteadOf=ssh://git@github.com/`
       - `-c url.https://github.com/.insteadOf=ssh://git@ssh.github.com:443/`
   - 当 `effective_transport == "ssh"` 时，完全沿用现有逻辑（官方 `github_known_hosts`、`-F none`、`IdentitiesOnly=yes`、`url.git@github.com:.insteadOf=https://github.com/`）。
3. **`gh` 定位、账号发现、网页登录与安装（`github_projects.py`）**：
   - `gh_executable()`：优先 `shutil.which("gh")`，兼容常见默认安装路径（macOS `/opt/homebrew/bin/gh`、`/usr/local/bin/gh`；Windows `Program Files\GitHub CLI\gh.exe`、`LOCALAPPDATA\Programs\GitHub CLI\gh.exe`）。
   - `token_for(login)`：抽取自现有 `gh()`，统一供 `github_projects.gh()` 与 `relay.run()` 复用。
   - `gh_logged_in_accounts()`：调用 `gh auth status --hostname github.com --json hosts` 解析所有 `state == "success"` 的登录名（兼容旧版 `gh` 不支持 `--json hosts` 时回退解析 `gh auth status --hostname github.com` 文本输出中的 `Logged in to github.com account <login>`）。
   - `gh_web_login(on_code=None, cancel_event=None)`：启动 `gh auth login --hostname github.com --git-protocol https --web`（无 `GH_TOKEN`/`GITHUB_TOKEN` 干扰，强制 `GH_BROWSER` 不阻塞或发送回车并监听输出），解析一次性设备码（`[A-Z0-9]{4}-[A-Z0-9]{4}`）和验证网址 `https://github.com/login/device` 回调 `on_code(code, url)` 供 UI 展示与一键复制打开；支持中途取消并终止子进程；完成后重新核对 `gh_logged_in_accounts()` 并返回新增/当前激活的 GitHub 登录名。
   - `install_gh()`：在用户明确点击「一键安装 gh」后执行：
     - Windows：调用 `winget install --id GitHub.cli -e --source winget --accept-package-agreements --accept-source-agreements`；
     - macOS：调用 `brew install gh`；
     - 若缺少包管理器或安装失败，抛出明确 `Stop` 并指引前往 `https://cli.github.com/`。

## 4. 界面升级（`key_wizard.py`、`project_ui.py`、`app.py`）

1. **账号授权向导（`key_wizard.py`，类名保持 `KeyWizard` 向后兼容）**：
   - 窗口标题更新为 `GitHub 账号授权向导`，菜单项更新为 `账号 → 账号授权向导…`。
   - 使用 `QTabWidget` 分为两个标签页（既有 SSH 控件属性名 `self.login`、`self.create`、`self.public`、`self.copy`、`self.open`、`self.check`、`self.status`、`self.close_button` 全部保留兼容）：
     - **SSH 密钥** 标签页：完整保留原一键创建、复制公钥、打开 GitHub、检测配置与保存绑定流程；账号下拉框列出 `accounts.logins`。
     - **GitHub CLI (`gh`) 登录** 标签页：
       - 显示本机 `gh` 检测状态；未安装时显示 **一键安装 GitHub CLI (gh)** 按钮与官网入口。
       - 提供 **导入本机已登录的 gh 账号**（一键检测 `gh auth status` 并全部记录到 RepoRelay 账号列表）与 **网页登录新 gh 账号**（展示 8 位一次性验证码、自动复制并打开 `https://github.com/login/device`，授权完成后自动记录账号）。
2. **管理账号对话框（`project_ui.py` `edit_accounts`）**：
   - 表格列升级为：`["GitHub 登录名", "SSH 私钥路径（可选）", "选择", "gh 登录", "双授权偏好"]`。
   - 展示全部 `accounts.logins`（含仅 `gh` 账号）；支持勾选/取消 `gh 登录`、清空或选择 SSH 私钥、为双授权账号选择 `优先 SSH` / `优先 gh (HTTPS)`。
   - 顶部工具栏按钮与建仓/匹配账号列表统一改为读取 `accounts.logins`（不再漏掉仅 `gh` 账号）。

## 5. 涉及文件与版本

- 修改：`accounts.py`、`relay.py`、`github_projects.py`、`key_wizard.py`、`project_ui.py`、`app.py`、`version.py`（`0.22.0` → `0.23.0`）、`README.md`、`CONTEXT.md`、`docs/开发状态.md`、`docs/开发记录.md`
- 测试：`test_accounts.py`、`test_key_wizard.py`、`test_app.py`

## 6. 验收标准

1. **仅 `gh` 账号完整闭环**：未配置任何 SSH 私钥、仅通过 `add_verified_gh("bob")` 或向导导入 `gh` 登录后，列表可自动匹配 `bob`，`Identity.check()` 通过，真实 Git 本地测试传输验证 `run()` 注入 `GH_TOKEN`、隔离 `credential.helper`、将 `git@github.com:` 临时改写为 `https://github.com/`，且 `.git/config` 远端不变、错误信息不泄露 token。
2. **双授权共存与偏好切换**：同一账号同时配置 SSH 私钥和 `gh` 登录时，默认 `effective_transport == "ssh"`；在管理账号切换为 `优先 gh (HTTPS)` 后 `effective_transport == "gh"`；删除 SSH 私钥后仍可由 `gh` 生效；移除整个账号后仍正确拦截。
3. **向导 `gh` 登录与安装**：离屏 Qt 测试覆盖导入已有 `gh` 账号、网页设备码登录（捕获验证码、复制、打开浏览器、完成后自动记录账号）、中途取消终止子进程、缺失 `gh` 时触发安装流程，以及既有 SSH 向导回归。
4. **管理账号与建仓兼容**：`edit_accounts` 支持仅 `gh` 行保存、拒绝无私钥且未启 `gh` 的行、保存双授权偏好；`app.py` 顶部计数、下拉选项、建仓/匹配账号均包含仅 `gh` 账号。
5. **全量回归**：`py_compile`、`git diff --check`、`python -m unittest -v` 全部通过。
