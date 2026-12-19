# RepoRelay · DSH 配置分包与安全同步工具规格

2026-12-19 · 目标版本 0.16.0 · 参考：`code/dsh-config-pack`（[README](../../../dsh-config-pack/README.md)）

## 1. 目标

在 RepoRelay 内集成跨平台（Windows / macOS）DSH 配置分包与安全同步小工具：
- 将 **非密钥配置、技能目录与 `link:` 本地插件源码** 展开同步到一个可 Git 传输的目录（默认 `<工作区>/dsh-config/`），方便 diff 和 RepoRelay 一键同步跨机传递。
- 将 **带密钥的文件**（`.credentials.yaml` 及扫描命中的密钥文件）单独打包为 `dsh-secrets-<时间戳>.zip`，并自动写入 `<同步目录>/.gitignore` 阻止上传。
- 在目标机导入时 **默认不覆盖已有的密钥文件**（例如插件仅升级时），并支持按模块勾选导入与覆盖前自动备份。

## 2. 功能范围与设计

### 2.1 入口
- 主窗口菜单栏新增 **工具 → DSH 配置打包与同步…**（打开 `dsh_pack_ui.py` 对话框）。
- `dsh_pack.py` 纯 Python 标准库实现（`zipfile`、`hashlib`、`json`、`pathlib`），无第三方依赖，不调用 PowerShell，Windows / macOS 通用。

### 2.2 导出 / 打包（`export_dsh_config`）
- **输入**：`dsh_home`（默认 `~/.dsh`）、`sync_dir`（默认 `<工作区>/dsh-config/`）、选项：`include_models`（默认 `True`）、`include_skills`（默认 `True`）、`include_plugins`（默认 `True`）、`pack_secrets`（默认 `True`）。
- **非密钥展开清单（写入 `sync_dir`）**：
  - `dsh/cordis.patch.yml`（存在才复制）
  - `dsh/profiles/desktop/cordis.patch.yml`（必需；`include_models=False` 时仅删除顶层 `llm-pi-ai`、`agent-default-model`、`subagent-model-selection-settings` 行块，其余字节原样保留）
  - `dsh/profiles/desktop/package.json`（必需）、`pnpm-lock.yaml`、`pnpm-workspace.yaml`（存在才复制）
  - `dsh/skills/**`、`dsh/skill-groups/**`（`include_skills=True` 且有文件时复制；扫描过程中遇到疑似密钥文件自动分流至密钥包，不写入展开目录）
  - `plugins/<name>/**`（`include_plugins=True` 时从 `desktop/package.json` 解析 `link:` 依赖并复制；排除 `node_modules`、`.git`、`.scratch`、`releases`、`.pack-staging*`、`*.zip`、`*.bak`；遇到疑似密钥文件同样分流至密钥包）
  - `manifest.json`：含 `packer: "reporelay-dsh-pack"`、`formatVersion: 1`、`generatedAt`、`includes`、`plugins`、`registryDepsNotPacked`、`files`（逐项 `path`、`bytes`、`sha256`）、`secretCount`（仅计数，不含路径内容或密钥值）、`warnings`。
  - `恢复说明.md`（简体中文）。
  - 注意：先在临时 staging 目录完成收集、校验与准备，全部成功后再替换 `sync_dir` 中受控条目（`dsh/`、`plugins/`、`manifest.json`、`恢复说明.md` 及旧 `manifest.files` 记载项），绝不删除用户的 `.git/`、`.gitignore` 或既有 `dsh-secrets-*.zip`。禁止 `sync_dir` 与 `dsh_home` 相同或存在包含关系；若 `sync_dir/manifest.json` 已存在且 `packer != "reporelay-dsh-pack"`，拒绝清理。
- **密钥分包（`dsh-secrets-<时间戳>.zip`）**：
  - 匹配规则（文件名小写匹配，排除 `*.pub` 公钥、`*.bak` / `*.bak.*`、`*.example*`、`*.sample*`、`*.template*`）：
    - 明确密钥文件：`.credentials.yaml`、`.credentials.yml`、`.credentials*.yaml`、`.credentials*.yml`、`.env`、`.env.*`、`*.env`、`*.pem`、`*.key`、`*.p12`、`*.pfx`、`*.ppk`、`id_rsa`、`id_ed25519`、`id_ecdsa`、`id_dsa`、`.npmrc`、`.netrc`、`.git-credentials`；
    - 关键字规则（**仅限配置扩展名** `.json`、`.yaml`、`.yml`、`.toml`、`.ini`、`.cfg`、`.conf`、`.env`、`.properties`，且豁免 `package.json`、`pnpm-lock.yaml`、`pnpm-workspace.yaml`、`cordis.patch.yml`、`skill.md`）：含 `secret`/`token`/`api_key`/`apikey` 关键字的配置文件（不误伤 `token_count.py`、`tokenizer.py`、`secret_guide.md` 等源码与文档）。
  - 仅在 `pack_secrets=True` 且存在匹配密钥文件时生成 `<sync_dir>/dsh-secrets-<时间戳>.zip`（同名冲突自动追加 `-2`、`-3`；POSIX 平台设 `0o600` 权限）。
  - **自动维护 `<sync_dir>/.gitignore`**：幂等确保包含 `# RepoRelay DSH 密钥保护` 规则块（`dsh-secrets*.zip`、`.credentials.yaml`、`.credentials.yml`、`.credentials*`、`secrets/`、`*.env`、`.env.*`、`*.pem`、`*.key`、`id_rsa`、`id_ed25519`），避免密钥被任何 Git 工具上传。
  - 若非密钥 YAML/JSON 配置文件（如 `cordis.patch.yml`）中检测到疑似明文 `apiKey:`（忽略注释行、空值、`${...}`、`$VAR`、`env:` 引用），仅告警文件与行号，**不擅自删改原配置**，也不打印具体 key 值。
- **所有 DSH 文本配置文件统一按 UTF-8 读写**（遵循 `docs/DSH/规则.md`）。

### 2.3 导入 / 恢复（`import_dsh_config`）
- **输入**：`sync_dir`、`dsh_home`（默认 `~/.dsh`）、可选 `secrets_zip`（默认自动检测 `sync_dir` 下最新的 `dsh-secrets-*.zip`）、选项：
  - `restore_configs`（默认 `True`）
  - `restore_models`（默认 `True`，受 `restore_configs` 门控；当 `restore_configs=True` 且 `restore_models=False` 时，若目标机已有 `profiles/desktop/cordis.patch.yml`，提取目标现有顶层 `llm-pi-ai`、`agent-default-model`、`subagent-model-selection-settings` 行块合并到剥离模型行并改写 `.dsh/` 路径后的新配置中，保留目标现有模型；目标缺失时直接写入剥离后的新配置）
  - `restore_skills`（默认 `True`）
  - `restore_plugins`（默认 `True`）
  - `restore_secrets`（默认 `True`，受 `overwrite_secrets` 保护）
  - `overwrite_secrets`（**默认 `False`**）
- **密钥保护硬规则**：
  - 导入 `dsh-secrets-*.zip` 中每一个文件时，若目标路径**已存在**且 `overwrite_secrets=False`，**一律跳过并保留本机原有文件**，明确记入结果 `kept_secrets` 与日志；
  - 仅当目标文件**不存在**，或用户显式勾选「强制覆盖已有密钥」并通过界面二次确认时，才先备份原文件再覆盖写回。
  - 典型场景「仅升级插件」：勾选 `restore_plugins=True`（或全勾但保持 `overwrite_secrets=False`），绝不会覆盖已有 `.credentials.yaml`。
- **校验与安全**：
  - 校验 `sync_dir/manifest.json` 存在且 `packer == "reporelay-dsh-pack"`；
  - 拒绝任何含 `..`、盘符、绝对路径或符号链接的条目（目录展开与密钥 zip 全量 zip-slip 检查）；
  - 逐项核对 `manifest.json` 中每个待恢复文件的 `sha256`；任一失败则整体拒绝，不改动 `~/.dsh`！
- **自动备份**：任何覆盖操作前，将目标机现有关键配置（`.credentials.yaml` 及 `desktop/{cordis.patch.yml,package.json,pnpm-lock.yaml,pnpm-workspace.yaml}`）备份至 `<dsh_home>/profiles/desktop/bak_config/dsh-config-backup-<时间戳>[-N]/`。
- **路径改写与插件排队兼容**：
  - 对恢复的 `cordis.patch.yml` 中的绝对 `.dsh/` 前缀改写为目标机 `dsh_home`（POSIX 正斜杠形式）；
  - 插件源码释放至 `<dsh_home>/dsh-config-pack-plugins/<name>/`；
  - 若同时恢复 `desktop/package.json`，将 `link:` 目标改写为上述释放目录；
  - **允许路径前缀**：`dsh-secrets-*.zip` 内仅允许 `dsh/.credentials*`、`dsh/skills/...`、`dsh/skill-groups/...`、`plugins/<name>/...`，分别受 `restore_secrets` / `restore_skills` / `restore_plugins` 门控；其中 `plugins/<name>/...` 释放至 `<dsh_home>/dsh-config-pack-plugins/<name>/...`；拒绝任何未授权路径、符号链接条目（`S_IFLNK`）与大小写归一化重复路径。
  - **POSIX 权限**：非 Windows 平台下，密钥 zip 与恢复/备份的密钥文件设 `0o600`，备份快照目录设 `0o700`。
  - **写入待安装清单**：兼容 `dsh-config-pack/index.js` 强校验格式 `{"version": 1, "createdAt": "<ISO-8601 UTC>", "plugins": [{"name": "<dirName>", "packageName": "<npm包名>", "dir": "<绝对路径>"}]}`；`link:` 改写使用 POSIX 正斜杠。
  - 注：与 `dsh-config-pack` 的预期差异为 `manifest.packer = "reporelay-dsh-pack"` 且备份目录对齐 `backup.mjs` 的 `<dsh_home>/profiles/desktop/bak_config/dsh-config-backup-<时间戳>[-N]/`。
- **脱敏要求**：任何异常、警告、日志、恢复报告、界面消息中均不得回显密钥值。

## 3. 验收入口与测试

- `test_dsh_pack.py`（全部使用临时目录 fixture，严禁读写真实 `~/.dsh`）：
  1. 导出分离：`.credentials.yaml` 与 `*.env` 仅进入 `dsh-secrets-*.zip`，不出现在展开目录 `dsh/` 或 `plugins/` 中；自动生成/幂等更新 `.gitignore` 且忽略 `dsh-secrets*.zip`。
  2. 不含模型配置时精确剥离顶层三块，保留 YAML 注释、缩进与换行。
  3. 非密钥 `cordis.patch.yml` 含明文 `apiKey: sk-...` 时触发脱敏告警且不泄露 key 值。
  4. 正常导入、路径改写（`.dsh/` 与 `link:`）、SHA-256 校验与覆盖前自动备份。
  5. **默认不覆盖已有密钥**：目标机已有 `.credentials.yaml` 时，`overwrite_secrets=False` 保留原文件内容并记入 `kept_secrets`；仅在缺失或 `overwrite_secrets=True` 时恢复（且先备份）。
  6. **仅升级插件场景**：`restore_configs=False, restore_skills=False, restore_plugins=True` 仅更新插件目录与待安装队列，完全不碰 `.credentials.yaml` 和现有配置。
  7. 安全防护：篡改 `manifest.json` 内文件 sha256 整体拒绝不改目标；密钥 zip 含 `../evil`（zip-slip）整体拒绝。
  8. 清理保护：重新导出不删除 `sync_dir/.git`、`.gitignore` 和既有 `dsh-secrets-*.zip`。
- `test_app.py`（离屏 Qt）：
  - 菜单栏「工具 → DSH 配置打包与同步…」存在，可打开 `DshPackDialog`，验证默认不勾选「强制覆盖已有密钥」，完成一次临时目录导出 → 导入闭环且保留现有密钥。
- 全量回归：`~/.venvs/reporelay/bin/python -m py_compile *.py && git -c core.whitespace=cr-at-eol diff --check && ~/.venvs/reporelay/bin/python -m unittest -v`。
- 发版：按 RepoRelay 项目规则，`0.16.0` 全量回归通过后提交、打 `v0.16.0` 标签并推送触发 GitHub Actions `Windows Release`。
