# 已提交大文件检查

目标版本 0.24.0。核心模块独立交付，界面和发布流程接入另行实施。

## 接口与边界

- large_files.check_committed_large_files(repo, upstream="") 返回 LargeFileReport。输入为 relay.Repo 和预览已取得的远端提交哈希。使用固定 repo.head，空上游检查全部可达历史，无本地提交返回空报告。
- report.repo_path、items（LargeFile 元组）、has_issues、summary、advice 分别供仓库定位、明细、暂停判断、中文摘要和建议使用。每项包含 repo_path、commit、path、size、size_text、advice。
- 使用 relay.run 只读遍历 upstream..repo.head，原始 NUL 分隔变更配合批量 cat-file 检查普通文件 blob。严格超过 relay.MAX_SIZE（10 MiB）才提示，不按扩展名豁免。按引入或修改的提交和路径报告，后续删除不抵消。合并遍历所有父线，仅对区别于所有父版本的合并结果另报，避免重复提示继承内容。忽略目录、链接、gitlink 和未提交文件。
- 不联网、不取凭证、不更改引用、索引、工作区或历史。仓库、路径、对象异常抛中文 relay.Stop，调用方单仓记录失败。

## 接入约定

预览取得 Plan 后用 plan.repo 和 plan.upstream 检查。结果中心按仓展示摘要、提交、路径、字节数、MiB 和建议，命中仓库单独确认前暂停，其他仓继续。确认绑定预览范围和明细，保留 publish 原有复核；快照或合并产生新提交后，在 push 前用实际新 head 复查，新增命中重新确认。保留 reason/snapshot 原自动提交保护，不自动改写历史。

## 验收

test_large_files.py 使用临时本地仓库验证首次及普通推送、阈值两侧、图片与二进制、增改后删除、已推送历史、多仓多文件、合并及中文空格路径、链接与 gitlink、只读性和异常。运行 py_compile、diff --check 和离屏全量 unittest。本轮不升版、不构建、不发版。

## 代码前预审

环境无 spawn_teammate，由只读子智能体 spec-reviewer（spec_reviewer）降级审查本规格、spec.md、sync-ignore.md、项目规则和 relay.py。结论无阻塞冲突。采纳固定哈希、根提交、关闭重命名检测、跳过纯权限变化、覆盖侧线与合并独有及继承上游三种情形；禁止部分克隆隐式取回对象，解码、系统错误与 missing 转为含仓库和原因的 Stop。保留 Plan 比较和原快照约定，实际推送哈希复核留给接入任务。按本次明确分工优先于默认发版规则。验证入口见上节。

## 2026-12-27 离线验证

macOS、Git 2.50.1，项目虚拟环境 py_compile 和 git diff --check（含暂存区）通过。新增 7 项单测独立通过（1.884 秒），离屏全量 unittest 共 141 项，140 通过，跳过 Windows 原地替换脚本实测，耗时 96.644 秒。检查依赖 Git 支持 --no-lazy-fetch，旧版不支持时按仓报错。界面确认、推送复核和 Windows 实机待后续验证。
