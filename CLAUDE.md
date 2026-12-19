<!-- REPORelay:COMMON:BEGIN -->
<!-- REPORelay:COMMON:SHA256=4898e91bd7fc64f05c6d40bf70389bbf8019bbf4dc16f5cf35b8c14f4e525024 -->
# 通用规则

## 1. 开始与恢复

1. 确认实际项目根目录、嵌套 Git 边界和已有改动。
2. 读目标项目 `README.md`。会修改源码、测试代码、构建配置或其他可执行代码的任务，预读按《代码开发规则》规格预审第 1 步执行；其他任务仅在中大型或跨会话时再读开发状态及开发记录最后一条，需要理解功能目标或验收标准时再读相关 `.scratch/<feature>/` 规格说明。
3. 按当前任务读取相关源码，不凭聊天摘要或旧计划认定已完成。
4. 用户说“同步仓库”时，默认同步当前仓库：先提交确认属于该仓库的本地更改，再拉取上游并以 merge（`git pull --no-rebase`）整合，最后推送；不 rebase、不强推。遇到嵌套仓库、第三方归档或归属不明的文件时，先确认提交范围；合并冲突意图不清时暂停询问。

## 2. 沟通、语言与工程原则

- 沿用目标项目的结构、命名、注释密度和技术约定，只解决任务范围内的问题。
- 所开发软件的客户默认使用简体中文：界面文字、提示与错误信息、命令行输出、面向使用者的文档默认写简体中文；代码标识符和内部注释沿用项目原有约定。项目另有语言要求时以项目 README 为准；现有英文界面文字在触及时顺手改为简体中文，不专门为此大改。
- 脱敏和安全规则只进行密码和秘钥类的，其他方面严禁设计。
- 保留未知字段、原始偏移、诊断信息及失败原因；未证实结论标为待验证，并写明所需证据。需求或方案有关键缺口时记录阻塞，不强行绕过。
- 新增可复用工具、安装配置或固定流程时，先写明前提、步骤、平台限制、验证与失败处理，再按授权执行，把实际可用结果回写文档。
- 开放式发散与方案设计：当用户询问“怎么办”“帮我想一下”，或先举例/提议再追问“还是怎么办”等开放式设计问题时，把用户的举例仅视为思考起点，主动跳出既有实现与用户已提选项进行第一性原理解剖与多维头脑风暴，挖掘跨文件/跨层级的替代路径，对比各思路优劣并给出组合架构设计。

## 3. 行为准则（Behavioral Guidelines）

**Tradeoff:** These guidelines bias toward caution over speed. For trivial tasks, use judgment.

### Think Before Coding

**Don't assume. Don't hide confusion. Surface tradeoffs.**

Before implementing:
- State assumptions explicitly. If uncertain, ask.
- If multiple interpretations exist, present them - don't pick silently.
- If a simpler approach exists, say so. Push back when warranted.
- If something is unclear, stop. Name what's confusing. Ask.

### Simplicity First

**Minimum code that solves the problem. Nothing speculative.**

- No features beyond what was asked.
- No abstractions for single-use code.
- No "flexibility" or "configurability" that wasn't requested.
- No error handling for impossible scenarios.
- If you write 200 lines and it could be 50, rewrite it.

Ask yourself: "Would a senior engineer say this is overcomplicated?" If yes, simplify.

### Surgical Changes

**Touch only what you must. Clean up only your own mess.**

When editing existing code:
- Don't "improve" adjacent code, comments, or formatting.
- Don't refactor things that aren't broken.
- Match existing style, even if you'd do it differently.
- If you notice unrelated dead code, mention it - don't delete it.

When your changes create orphans:
- Remove imports/variables/functions that YOUR changes made unused.
- Don't remove pre-existing dead code unless asked.

The test: Every changed line should trace directly to the user's request.

### Goal-Driven Execution

**Define success criteria. Loop until verified.**

Transform tasks into verifiable goals:
- "Add validation" → "Write tests for invalid inputs, then make them pass"
- "Fix the bug" → "Write a test that reproduces it, then make it pass"
- "Refactor X" → "Ensure tests pass before and after"

For multi-step tasks, state a brief plan:
```
1. [Step] → verify: [check]
2. [Step] → verify: [check]
3. [Step] → verify: [check]
```

Strong success criteria let you loop independently. Weak criteria ("make it work") require constant clarification.

**These guidelines are working if:** fewer unnecessary changes in diffs, fewer rewrites due to overcomplication, and clarifying questions come before implementation rather than after mistakes.
<!-- REPORelay:COMMON:END -->

<!-- REPORelay:DEVELOPMENT:BEGIN -->
<!-- REPORelay:DEVELOPMENT:SHA256=2f17baac2ccdbcde1c0aeb9dd22637c4b5579cb03f0eac01fe8e8cb3b26f6100 -->
# 代码开发规则

## 1. 文档职责与脚本位置

- 项目根目录保留一个短小的 `README.md` 作为入口；详细状态、记录和专题流程放入项目的 `docs/` 或更具体的子目录，功能规格和任务放入 `.scratch/<feature>/`。
- 处理某个项目时，只读取本文件、该项目 README 和当前任务需要的专用文档；不要遍历其他项目的说明。
- 新增项目专用说明时，先放入目标项目目录，再从上层入口提供一行引用；不把专用内容复制到通用规则。
- `README.md` 是项目入口与操作契约：说明项目目标、稳定需求、入口、依赖、使用/验证方式、使用边界和恢复顺序，保持短小，面向首次进入项目的人或 Agent。
- `CONTEXT.md` 是领域上下文与协作词汇：记录非显然的领域术语、对象关系、系统边界、不变量、关键决策、已验证事实及待验证问题，供后续 Agent 建立共同语境。
- 二者边界：README 回答“项目是什么、要解决什么、从哪开始、怎么使用/验证”，CONTEXT 回答“这些词和事实如何理解、为什么受这些约束”；不要在 CONTEXT 重复 README 的入口/需求，也不要在 README 堆积领域调查、决策推理或临时状态。
- 功能规格、验收条件和任务放入 `.scratch/<feature>/`，任务状态和历史记录分别写入 `docs/开发状态.md`、`docs/开发记录.md`。
- **脚本位置硬规则**：测试文件一律放本项目自己的 `test/` 目录（项目已有 `tests/` 或平铺 `test_*.py` 等其他测试目录约定时沿用）；开发、构建、调试工具脚本放 `tools/` 或 `scripts/`（沿用项目现有约定）。`.scratch/` 只放规格类内容，且只允许 md 及其他文本文件；严禁在其中放任何脚本或可执行内容（js/mjs/cjs/py/ps1/bat/cmd/sh/cs 等）。调研脚本完成验证后必须归位到上述目录；一次性产物列清单确认后删除。

## 2. 持续开发与任务分级

README、CONTEXT 和 ADR 记录相对稳定的入口、领域语境和长期决策；`.scratch/<feature>/` 承载功能规格和任务，开发状态和记录承载项目生命周期。聊天不是唯一状态来源。中大型或跨会话开发项目按需维护以下文档；小项目可将必要内容合并到 README。

按规模处理：

- **S 小修**：通常为 1～2 个文件、范围明确、无接口/依赖/设备影响。完成修改和最小验证；默认不新增或更新状态、记录文档。若入口、稳定需求、依赖或使用流程发生变化，仍须更新 README。同一项目连续小修累计第 3 次代码更改起，须把这批小修的目标、范围、验收标准和验证结果收敛到 `.scratch/<feature>/` 规格（新建或并入既有规格），后续修改先对照该规格。
- 每份功能规格都必须标明本次目标项目版本号。用户明确指定目标版本号时，按该版本号制定规格、实施和验收；未指定时按项目规模对应的版本递增规则确定，并在开始实施前写入规格。目标版本调整时同步更新规格。
- 每个项目版本都必须对应 Git 提交：一轮项目改动完成后，按规模递增该项目版本号，并将该版本中该项目的全部相关改动一并提交到项目所属的 Git 仓库；不要按文件或零散功能拆成多个版本提交。S 级小改进或小 bug 修复递增 `0.0.1`，M 级普通开发递增 `0.1.0`，L 级大型任务按实际改动数量递增 `0.1.0 × n`（`n` 为改动数量）。提交日志使用本次改动的具体描述。
- **M 普通开发**：涉及多个文件或行为变化，但范围明确。按需在 `.scratch/<feature>/` 中补充规格和任务；阶段状态、阻塞或下一步变化时更新开发状态；每次验证和关键修改追加开发记录。
- **L 大型任务**：架构调整、依赖变化、设备/部署、需求不清或需要跨会话恢复。使用完整的 `.scratch/<feature>/` 规格、任务、状态和记录流程；领域术语或长期技术决策变化时同步更新 CONTEXT 或 ADR。

用户以 plan 模式（或要求先出计划再实施）时，确认后的计划同样须收敛为 `.scratch/<feature>/` 规格再开始实现；后续修改以该规格为准。

| 文档 | 内容与更新时机 |
| --- | --- |
| `README.md` | 项目目标、稳定需求、入口、依赖、使用/验证方式、使用边界与恢复顺序；目标、需求、入口或流程变化时更新 |
| `CONTEXT.md` | 非显然的领域术语、对象关系、系统边界、不变量、已验证事实及待验证问题；领域语境或约束变化时更新 |
| `docs/adr/` | 重要且需要长期追溯的技术决策、备选方案、理由和后果；决策确定、替代或废弃时更新对应 ADR |
| `.scratch/<feature>/` | 当前功能的规格、目标项目版本号、验收条件、阻塞关系和任务；功能范围、目标版本或验收要求变化时更新 |
| `docs/开发状态.md` | 当前阶段、日期、已完成、未完成、阻塞、风险及一个首要下一步；仅在跨会话或持续开发任务的阶段变化、阻塞或中断时更新 |
| `docs/开发记录.md` | 按日期追加目标、关键修改和实际验证；记录中大型任务的历史事实，不写聊天流水，保持精简 |

文档边界：README 回答“项目是什么、要解决什么以及如何使用”，功能规格回答“本次改什么、如何验收”，状态回答“现在到哪里”，记录回答“实际做了什么”；CONTEXT 和 ADR 分别记录领域语境与长期技术决策。

## 3. 批量操作、构建与验证

- **批量操作与 Git 安全**：严禁全库盲目批量正则替换导致编码损坏，严禁在待改名目录内部执行重命名，Git 恢复必须限定在目标子目录，严禁盲跑全局 `reset --hard`。
- **构建产物边界**：交付包与构建产物不提交进 Git；构建前只清理当前项目、当前版本对应的构建输出（文件或子目录），确保该输出范围只保留本次构建结果；保留共享输出根目录、其他项目目录、当前项目其他版本产物及已有发布包。具体输出路径与命名规则以本项目专有规则和构建脚本为准。
- **固化构建脚本**：项目需要构建可运行程序时，首次成功构建出 `.exe` 或其他可执行程序后，将已验证的构建与打包步骤固化为项目内的构建或打包脚本；后续构建统一使用该脚本。
- **直接打开验证**：开发需要打开具体文件或项目的软件时，优先提供命令行路径参数以便启动后直接载入（路径含空格时也须可用）；不适合命令行时，提供软件内可快速访问的等效入口。将用法写入项目 README，验证时优先使用该入口，减少手动导航和对用户鼠标/前台的占用。

## 4. 验证与交接

中大型任务每次验证记录：命令或人工步骤、输入与配置、实际结果，保持记录简短，最好每行一条即可。小修在汇报中说明实际检查结果即可。

- **代码变更汇报**：完成涉及源码、测试、构建配置或其他可执行内容的改动后，回复必须包含以下三项；纯文档改动不适用：
  - `提交：<包含本次改动的短哈希>`；没有对应提交时写 `未提交`，不为满足格式而自动提交。
  - `修改后版本：<项目版本号>`；项目没有版本号或本次版本未变时写 `不适用`。
  - `构建目录：<本次实际构建输出目录>`；未构建或不适用时写 `不适用`。
- 中大型任务完成或中断前，先更新当前状态，再追加开发记录；目标、稳定需求、入口或使用范围变化时更新 README。小修不要求回写状态和记录文档。
- 交接至少说明最后完成点、未完成动作、当前错误或阻塞、环境依赖及下一步前提。检查实际修改的路径、链接和敏感信息。
- 本阶段验收满足、验证结果与遗留风险记录完整才标为完成；失败或缺失的本阶段验证不能略过。后续现场验收可单独标为“待现场验证”，不混同于离线开发完成。

## 5. 代码修改前的规格预审

当任务会修改源码、测试代码、构建配置或其他可执行代码时，第一次代码编辑前必须完成一次规格预审。纯文档编辑、状态记录、只读检查和单纯重新运行已有构建不触发本规则。预审按任务规模分级：S 级小修（定义同第 2 节 S 分级）免派子智能体——完成第 1 步预读后按第 2 步审查清单自查，结论按第 4 步记录，发现的冲突按第 3 步处理；预读或自查发现规格冲突、范围不清或验收缺口时，升级为完整预审。M 级、L 级任务执行完整预审。

预审按以下顺序执行：

1. 先按《通用规则》“开始与恢复”确认项目根目录、嵌套 Git 边界和工作区改动，再读取目标项目 README、CONTEXT、当前开发状态、最近开发记录，以及 `.scratch/` 下与任务相关的规格和 issue；优先读取状态为 `ready-for-agent` 或同等未完成状态的任务文件。
2. 规格审查者以 `spawn_teammate` 建立为常驻 teammate（固定命名 `spec-reviewer`），每个对话只建一个、全程复用，以成本节约为原则：首次预审建立审查者后，后续审查用 `send_message` 继续向它提出请求，让它保留已读规格、已发现的冲突和结论，只增量阅读新材料，不每次新开审查者。需要低成本审查模型（如 `gpt-6-luna`、flash 系列）时在会话层选择。仅当环境完全无法建立 teammate 时，才降级为 `subagent` 派发（每次请求都是全新上下文，由审查者自行阅读预读材料和当前源码补足），并在预审记录中注明该限制。审查者必须掌握预读材料和当前相关源码，检查需求覆盖、规格之间的冲突、规格与现状的偏差、过期结论、缺失验收条件和需要补充的测试，并只返回审查意见，不修改源码、测试、配置或文档。
3. 等待审查结果。主智能体（lead）逐条处理审查意见：已确认的约束纳入实现计划；相互冲突的规格按当前用户要求、项目级规则、目标项目 README/CONTEXT、专题规格的优先级解决；无法安全判断的冲突先记录为阻塞，不带着未决冲突修改代码。
4. 在开始代码编辑前记录预审范围、审查结论与来源（`spec-reviewer` teammate，或 S 级自查；降级派发时为子智能体并注明限制）和冲突处理决定。只有当相关规格已读、审查已完成、未决冲突已解决或明确记录为阻塞时，才进入实现。

完成条件是：代码修改开始前，能列出本次实际采用的规格文件、审查结论与来源（`spec-reviewer` teammate、降级的子智能体，或 S 级自查）、每个冲突的处理决定，以及对应的验证入口。

## 6. 协作约定（Issue / 标签 / 域文档）

- **Issue tracker**：Issues and specs live as local Markdown files under `.scratch/`; use a project-prefixed feature slug for project-specific work.
- **Triage labels**：Use the default five labels: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, and `wontfix`.
- **Domain docs**：Maintain project-specific `CONTEXT.md` files for non-obvious domain context and invariants.
<!-- REPORelay:DEVELOPMENT:END -->

<!-- REPORelay:PROJECT:BEGIN -->
# 项目专有规则

- **发版规则**：RepoRelay 每个 `0.1.0` 级版本升级（M/L 级功能迭代）完成后，在全量回归通过的前提下默认提交代码、打与 `version.APP_VERSION` 一致的 `vX.Y.Z` 标签并推送远端，以触发 GitHub Actions `Windows Release`（[.github/workflows/release.yml](.github/workflows/release.yml)）自动构建并发布 Windows 绿色发布包。
- **测试目录约定**：本仓库采用根目录平铺 `test_*.py` 约定，新测试继续沿用此结构。
- **发布包命名**：Windows 绿色包目录保持 `RepoRelay/`，压缩包保持 `RepoRelay-win64.zip`，主程序为 `syntecRepoRelay.exe`。
<!-- REPORelay:PROJECT:END -->
