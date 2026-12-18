"""原地建仓、首份快照和父仓库移交。"""
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

import github_projects
import manifest
from relay import (Identity, Plan, Stop, fetch, inside_worktree, inspect, linked, paths_input,
                   preview, publish, run, scan, snapshot)


@dataclass(frozen=True)
class Parent:
    path: Path
    rel: str
    head: str
    ignore: bytes
    ignored: bool
    tracked: tuple
    modes: tuple
    branch: str


@dataclass(frozen=True)
class Project:
    root: Path
    destination: str
    create: bool
    attached: bool
    parent: Parent | None
    plan: Plan
    visibility: str = "private"
    allow_root: bool = False
    allow_external: bool = False


def literal(name):
    return ":(top,literal)" + name


def ignore_rule(name):
    return "/" + re.sub(r"([*?\[\]\\])", r"\\\1", name)


def parent_info(root, path, *, allow_root=False, allow_external=False):
    outside = not path.is_relative_to(root)
    if (not path.is_dir() or (path == root and not allow_root) or (outside and not allow_external)
            or path.resolve() != path or inside_worktree(path)):
        raise Stop("请选择工作区内的普通子文件夹，不能选择根目录、链接或工作树")
    if path == root or outside:
        for p in (path, *path.parents):
            meta = p / ".git"
            if linked(p) or linked(meta) or (meta.exists() and not meta.is_dir()):
                raise Stop("不可选择链接、子模块或工作树")
            if p != path and meta.exists() and outside:
                raise Stop("外部目录位于另一个 Git 仓库内，请先打开该仓库所在工作目录")
        if (path / ".git").exists() and run(path, "rev-parse", "--show-prefix"):
            raise Stop("仓库根目录变更")
        return None
    rel = path.relative_to(root).as_posix()
    manifest.validate_path(rel)
    owner = None
    for p in (path, *path.parents):
        meta = p / ".git"
        if linked(p) or linked(meta) or (meta.exists() and not meta.is_dir()):
            raise Stop("不可选择链接、子模块或工作树")
        if p == path or not meta.exists():
            continue
        if not p.is_relative_to(root):
            raise Stop("上层还有仓库，请从最外层仓库打开工作区")
        if run(p, "rev-parse", "--show-prefix"):
            raise Stop("父仓库根目录不匹配")
        name = path.relative_to(p).as_posix()
        spec = literal(name)
        head = run(p, "rev-parse", "--verify", "-q", "HEAD", optional=True)
        tracked = run(p, "ls-files", "--stage", "-z", "--", spec)
        old = run(p, "ls-tree", "-r", "-z", head, "--", spec) if head else ""
        if owner:
            if tracked or old:
                raise Stop("更高层仓库也跟踪项目，请先处理重叠")
            continue
        if any(row.startswith("160000 ") for row in (tracked + old).split("\0")):
            raise Stop("不能自动移交 Git 子模块或 gitlink")
        if run(p, "diff", "--cached", "--name-only", "-z", "--", spec):
            raise Stop("项目在父仓库有已暂存改动，请先处理")
        ignore = p / ".gitignore"
        if linked(ignore):
            raise Stop("父仓库 .gitignore 是链接")
        ignored = bool(run(p, "check-ignore", "--no-index", "--stdin", "-z",
                           data=paths_input([name + "/"]), optional=True))
        content = ignore.read_bytes() if ignore.exists() else b""
        files = tuple(row.split("\t", 1)[1][len(name)+1:] for row in tracked.split("\0") if row)
        if any(not f for f in files):
            raise Stop("父仓库同名路径为文件，不能移交")
        modes = tuple(row.split(" ", 1)[0] for row in tracked.split("\0") if row)
        branch = run(p, "symbolic-ref", "-q", "HEAD", optional=True)
        owner = Parent(p, name, head, content, ignored, files, modes, branch)
    return owner


def inherit_excludes(path, parent):
    # 新仓库不再继承父仓的 .gitignore。仅保留当前确实被忽略的文件。
    if not parent or parent.ignored:
        return
    names = run(path, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    names = [parent.rel + "/" + n for n in names if n and not n.endswith("/")]
    if not names:
        return
    ignored = run(parent.path, "check-ignore", "--no-index", "--stdin", "-z",
                  data=paths_input(names), optional=True)
    if ignored:
        rules = [ignore_rule(n[len(parent.rel)+1:]) for n in ignored.split("\0") if n]
        if any("\n" in r or "\r" in r for r in rules):
            raise Stop("忽略文件名含换行，需手动处理")
        target = path / ".git/info/exclude"
        if linked(target) or linked(target.parent):
            raise Stop("子仓库排除文件路径包含链接")
        target.parent.mkdir(exist_ok=True)
        with target.open("ab") as stream:
            stream.write(("\n# RepoRelay\n" + "\n".join(rules) + "\n").encode())


def prepare(root, path, destination, create, key="", *, visibility="private", allow_root=False, allow_external=False):
    if visibility not in ("private", "public"):
        raise Stop("仓库可见性必须是私有或公开")
    if isinstance(key, Identity):
        key.check()
        if create and key.login and key.login != destination.split("/")[0].casefold():
            raise Stop("请核对所选账号与目标仓库所有者")
    parent = parent_info(root, path, allow_root=allow_root, allow_external=allow_external)
    url = github_projects.private_url(destination) if create else destination
    manifest.validate([dict(path=".", url=manifest.ssh_url(url), branch="main")])
    if not (path / ".git").exists():
        run(path, "init", "-b", "main")
    attached = bool(run(path, "remote"))
    repo = inspect(path, pending_url=url)
    if attached and (create or not manifest.same_remote(repo.url, url)):
        raise Stop("已有远端，请选择已有地址并填写原地址，不会替换远端")
    if not attached and run(path, "ls-remote", "--get-url", url) != url:
        raise Stop("本机 Git 改写了目标地址，请核对配置")
    children, errors = scan(path)
    if errors:
        raise Stop("扫描未完成 · " + errors[0])
    if attached:
        plan = preview(repo, children, key)
    else:
        inherit_excludes(path, parent)
        upstream = ""
        if not create:
            refs = run(path, "ls-remote", "--heads", url, key=key)
            if refs:
                if not any(r.endswith("\trefs/heads/" + repo.target) for r in refs.splitlines()):
                    raise Stop("远端已有其他分支，请先核对地址和目标分支")
                run(path, "fetch", "--no-tags", "--no-recurse-submodules", url,
                    "refs/heads/" + repo.target, key=key)
                upstream = run(path, "rev-parse", "--verify", "FETCH_HEAD^{commit}")
                if not repo.head or run(path, "rev-list", "-1", upstream, "--not", repo.head):
                    raise Stop("远端含未整合的历史，请先克隆或手动合并")
        ahead = int(run(path, "rev-list", "--count", repo.head,
                        *(["--not", upstream] if upstream else []))) if repo.head else 0
        with tempfile.TemporaryDirectory() as tmp:
            plan = snapshot(repo, children, key, Path(tmp) / "index", upstream, ahead,
                            pending_url=url)
    if not plan.changes and not repo.head:
        raise Stop("没有可提交的文件，已保留本地空仓库，未创建远端")
    return Project(root, destination, create, attached, parent, plan,
                   visibility=visibility, allow_root=allow_root, allow_external=allow_external)


def send(project, key, message):
    plan = project.plan
    repo = plan.repo
    path = repo.path
    if not message.strip():
        raise Stop("请填写提交说明")
    if prepare(project.root, path, project.destination, project.create, key,
               visibility=project.visibility, allow_root=project.allow_root,
               allow_external=project.allow_external) != project:
        raise Stop("预览后项目或父仓库变化，请重新预览")
    if not project.attached:
        if project.create:
            github_projects.create_repo(project.destination, getattr(key, "login", ""),
                                        public=(project.visibility == "public"))
        run(path, "remote", "add", "origin", repo.url)
    children, errors = scan(path)
    if errors or inspect(path) != repo:
        raise Stop("仓库状态已变化，请重新扫描并使用已有地址重试")
    publish(plan, children, key, message)
    updated = inspect(path)
    if updated.url != repo.url or updated.target != repo.target or not updated.head:
        raise Stop("推送后分支或地址变化，暂停父仓移交")
    if fetch(updated, key) != updated.head:
        raise Stop("未核实子仓远端提交，暂停父仓移交")
    return updated


def handover(project, published, key=""):
    parent = project.parent
    if not parent or (parent.ignored and not parent.tracked):
        return "父仓无需修改"
    path = published.path
    if (path != project.plan.repo.path or inspect(path) != published
            or fetch(published, key) != published.head
            or parent_info(project.root, path) != parent):
        raise Stop("远端、项目或父仓已变化，未移交")
    p = parent.path
    if any((p / ".git" / name).exists() for name in (
            "MERGE_HEAD", "rebase-apply", "rebase-merge", "CHERRY_PICK_HEAD",
            "REVERT_HEAD", "sequencer", "index.lock")):
        raise Stop("父仓有未结束的 Git 操作")
    if not parent.branch:
        raise Stop("父仓为游离 HEAD，未移交")
    # 子仓的 HEAD 必须完整覆盖原父仓跟踪的文件。排除项不能变成未备份的删除。
    tree = run(path, "ls-tree", "-r", "-z", published.head)
    files = {r.split("\t", 1)[1]: r[:6] for r in tree.split("\0") if r.startswith("100")}
    missing = set(parent.tracked).difference(files)
    if missing:
        raise Stop("子仓快照未包含父仓跟踪文件 · " + sorted(missing)[0])
    for name, mode in zip(parent.tracked, parent.modes):
        if files[name] != mode or not (path / name).is_file() or linked(path / name):
            raise Stop("父仓跟踪文件类型或权限不一致 · " + name)
    if run(path, "diff", "--name-only", "-z", "HEAD") or run(path, "diff", "--cached", "--name-only", "-z"):
        raise Stop("子仓快照后出现修改，未移交")
    ignore = p / ".gitignore"
    paths = []
    if not parent.ignored:
        if run(p, "status", "--porcelain", "--", ".gitignore"):
            raise Stop("父仓 .gitignore 有未提交更改，请先处理")
        eol = b"\r\n" if b"\r\n" in parent.ignore else b"\n"
        rule = (ignore_rule(parent.rel) + "/").encode()
        content = parent.ignore
        if content and not content.endswith(b"\n"):
            content += eol
        ignore.write_bytes(content + rule + eol)
        if not run(p, "check-ignore", "--no-index", "--stdin", "-z",
                   data=paths_input([parent.rel + "/"]), optional=True):
            raise Stop("新增规则未生效，请检查父仓 .gitignore，尚未移出索引")
        paths.append(".gitignore")
    with tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "index"
        run(p, "read-tree", parent.head or "--empty", index=index)
        if paths:
            run(p, "add", "--", ".gitignore", index=index)
        if parent.tracked:
            paths.append(literal(parent.rel))
            run(p, "rm", "-r", "--cached", "--", literal(parent.rel), index=index)
        expected = run(p, "write-tree", index=index)
        run(p, "commit", "-m", "将 " + parent.rel + " 交由独立仓库管理", index=index)
        if run(p, "rev-parse", "HEAD^{tree}") != expected:
            raise Stop("父仓提交内容变化，请核对索引")
        run(p, "reset", "-q", "HEAD", "--", *paths)
    return "父仓已本地提交 " + run(p, "rev-parse", "--short", "HEAD") + "，未推送"
