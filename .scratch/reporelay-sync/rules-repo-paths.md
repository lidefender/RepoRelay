# RepoRelay 规则同步：仓库相对路径自动计算规格

2026-12-21 · 目标版本 0.22.0 · 状态：已实现并纳入 0.22.0；离线验证完成，真实工作区待验

## 1. 背景与目标

工作区主规则 `CLAUDE.md` 的 `COMMON`（通用规则）段需要声明常用仓库（如 `code`、`新代基础知识`、`myagent`）的相对路径，但各子仓库在工作区中的目录深度不同（1 级如 `RepoRelay`、2 级如 `github/LadDiff`、3 级如 `plugin/Plugin范例/Plugin`）。

本迭代在保持现有三段式规则同步（`0.14.0` / `0.15.0`）全部保护机制和向后兼容的前提下，支持在 `COMMON` 段内声明专用的 `REPO_PATHS` 区块：同步到每个子仓库时，由 RepoRelay 依据工作区地址清单 `github-仓库地址.json` 自动计算该子仓库到各锚点仓库的相对路径并写入，不猜测、不改写正文其余链接。

## 2. 已确认需求与边界

1. **采用方案 A（独立路径声明区块）**：只在 `COMMON` 段内的 `<!-- REPORelay:REPO_PATHS:BEGIN -->` 与 `<!-- REPORelay:REPO_PATHS:END -->` 之间解析并重算路径；正文其余段落及链接原样下发，不扫描、不猜测。
2. **由软件自动计算与改写**：子仓库的相对路径由 RepoRelay 在预览与同步时按目标子仓库实际路径自动计算，不提供子仓库手动覆写；若子仓库共享段被本地手改，仍按既有 `SHA256` 校验拦截。
3. **不扩大同步对象范围**：仍仅同步工作区内的独立子仓库；根仓库、同级知识库（`新代基础知识`）与外部目录项目（`myagent` 等）继续排除，不参与规则同步。
4. **锚点路径来源**：直接复用当前工作区的地址清单 `github-仓库地址.json`（含 `root`、`sibling`、`external` + `relative`，及主窗口已加载的自定义清单路径与本机外部目录覆写 `catalog_overrides`），不新增独立配置界面。
5. **不支持跨盘符**：若锚点仓库与目标子仓库位于不同盘符（Windows 下无法计算相对路径），禁止降级为绝对路径，直接报错/暂停该项。

## 3. 标记格式与校验规则

### 3.1 区块标记

在 `COMMON` 分区内可选包含至多一对起止标记（独占一行、大小写固定）：

```markdown
<!-- REPORelay:REPO_PATHS:BEGIN -->
- `code`：`.`（独立代码项目主工作区）
- `新代基础知识`：`../新代基础知识`（SYNTEC / CNC / PLC / 机器人知识库）
- `myagent`：`../myagent`（Agent / AI / 工具与通用软件知识库）
<!-- REPORelay:REPO_PATHS:END -->
```

### 3.2 `parse_document()` 校验规则

- **可选性**：主文件与子文件均允许不包含 `REPO_PATHS` 区块；不含时行为与 `0.21.0` 完全一致，也不依赖 `github-仓库地址.json`。
- **位置限制**：`REPO_PATHS` 区块仅允许出现在 `COMMON` 分区标题行（`# 通用规则`）之后、`<!-- REPORelay:COMMON:END -->` 之前；若出现在 `DEVELOPMENT`、`PROJECT` 或分区外，抛出 `RuleError`。
- **结构限制**：禁止嵌套、未闭合、多余 `END`、重复出现第二对 `REPO_PATHS` 区块，以及 `REPO_PATHS` 大小写错误。
- **行格式限制**：区块内允许空行；所有非空行必须匹配：
  ```
  ^\s*[-*]\s+`(?P<name>[^`\r\n]+)`\s*[:：]\s*`(?P<path>[^`\r\n]+)`.*$
  ```
  - 区块内至少包含 1 条有效记录，否则抛出 `RuleError`。
  - 同一区块内仓库名不可重复（按 NFC + casefold 判重），否则抛出 `RuleError`。
  - 任意非空行不匹配上述格式时抛出 `RuleError` 并指出行号与预期格式。

## 4. 锚点解析与相对路径计算

1. **仅当主规则包含 `REPO_PATHS` 区块时加载清单**：
   - 清单文件默认为 `root / "github-仓库地址.json"`，调用方可传入 `catalog_file`（如主窗口自定义的清单路径）与 `catalog_overrides`。
   - 若清单文件不存在、为链接、格式非法，抛出 `RuleError`（预览直接报源配置错误）。
   - 对 `REPO_PATHS` 中声明的每个仓库名 `name`，在清单 `book.entries` 中按精确匹配（次选 NFC + casefold 匹配）查找对应 `Entry`：
     - 未在清单中登记：抛出 `RuleError`。
     - `entry.target(root, catalog_overrides)` 为 `None`（例如无 `relative` 且无本机路径覆写的外部仓库）：抛出 `RuleError`。
   - 解析得到锚点磁盘路径映射 `anchor_paths: dict[str, Path]`。
2. **相对路径计算 `_rel_posix(anchor_path, from_repo)`**：
   - 先比对 `os.path.splitdrive(str(anchor_path))[0].casefold()` 与 `os.path.splitdrive(str(from_repo))[0].casefold()`，不一致则抛出 `RuleError("不支持跨盘符计算相对路径：...")`。
   - 调用 `os.path.relpath(str(anchor_path), str(from_repo))`，捕获 `ValueError` 并转为 `RuleError`；将反斜杠统一替换为 `/`（POSIX 风格）。
   - 替换时仅替换该行 `(?P<path>...)` 部分，保留行前缀、冒号样式（`:` / `：`）、行尾说明文本及原换行风格。

## 5. 与 SHA256 校验及并发保护的交互

1. **渲染态哈希**：
   - 对每个目标子仓库 `repo_path`，先基于主规则和 `anchor_paths` 渲染该仓库预期的 `COMMON` 正文（`DEVELOPMENT` 不变）。
   - 写入子仓库的 `<!-- REPORelay:COMMON:SHA256=... -->` 为**该子仓库渲染后 `COMMON` 正文**的 LF 归一化 SHA-256。
   - 日常更新时：
     - 本地防手改校验仍为 `doc.sections[s].normalized_hash != doc.sections[s].sha256`；
     - 差异判定改为 `doc.sections[s].normalized_hash != expected_hashes[s]`。
   - 效果：重复同步零写入幂等；子仓库搬迁到不同深度或清单中外部仓库相对路径更新时，日常同步自动检出差异并更新；子仓库手改路径仍会被防手改校验拦截。
2. **跨盘或单仓渲染异常隔离**：
   - 若某锚点路径与目标子仓跨盘符，抛出 `RuleError` 并阻止该仓写入（若所有子仓均在同盘 `root` 下，跨盘锚点会在预检阶段直接拦截）。
3. **预览后变更复核（`apply()`）**：
   - `RulePlan` 记录本次使用的 `catalog_file`、`catalog_raw`（未加载清单时为 `None`）及 `anchor_paths`。
   - `apply()` 确认写入前及每仓写入前，除复核主规则共享段哈希外，当 `catalog_raw is not None` 时同时复核清单文件当前原始字节未发生变化（否则中止并提示“预览后地址清单已发生变化，请重新预览”）。
4. **规则编辑器（`rules_ui.py`）**：
   - 主规则编辑实时调用 `parse_document(..., is_source=True)`，自动校验 `REPO_PATHS` 语法错误并拦截非法保存。
   - 子仓库编辑仅允许改 `PROJECT` 段，`COMMON` 含 `REPO_PATHS` 及渲染后 `SHA256` 保持逐字节不变。

## 6. 涉及文件与版本

- 修改：`rules.py`、`app.py`、`version.py`（`0.21.0` → `0.22.0`）、`README.md`、`CONTEXT.md`、`docs/开发状态.md`、`docs/开发记录.md`
- 测试：`test_rules.py`、`test_app.py`

## 7. 验收标准

1. **多级子仓正确重算**：1 级（`app1`）、2 级（`github/LadDiff`）、3 级（`plugin/Plugin范例/Plugin`）子仓同步后，`code`、`新代基础知识`、`myagent` 分别得到 `..`/`../../新代基础知识`/`../../myagent`、`../..`/`../../../新代基础知识`/`../../../myagent`、`../../..`/`../../../../新代基础知识`/`../../../../myagent`，其余正文与说明文字逐字节保留。
2. **正文其他路径不误伤**：`COMMON` 正文里的 `README.md`、`docs/开发状态.md`、`.scratch/<feature>/` 及示例代码中的 `../foo` 保持原样不变。
3. **幂等与防手改**：同步后再次预览全仓 `unchanged`；手动改动子仓 `REPO_PATHS` 中的某条路径后，日常更新拦截并报共享段本地修改。
4. **清单变动自动更新 & 并发保护**：修改 `github-仓库地址.json` 中外部仓库 `relative` 后，日常更新自动检出 diff 并刷新子仓；若在预览与确认之间修改清单文件，`apply()` 中止并提示重新预览。
5. **向后兼容**：主规则不含 `REPO_PATHS` 时，即使工作区没有 `github-仓库地址.json` 也能正常同步，现有全部测试零回归。
6. **错误拦截**：缺失清单、未登记仓库名、无相对路径/覆写的外部仓库、跨盘符路径、`REPO_PATHS` 放在 `DEVELOPMENT`/`PROJECT`、格式非法、重复仓库名、空区块均明确报错拦截。
7. **外部仓库仍排除**：同级知识库与外部目录项目继续被规则同步排除。
8. **主窗口接线**：`app.py` 的 `sync_rules()` 传入自定义 `catalog_file` 与 `catalog_overrides`，离屏 Qt 测试通过；全量 `python -m unittest -v`、`py_compile`、`git diff --check` 通过。
