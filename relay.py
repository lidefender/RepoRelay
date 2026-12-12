"""RepoRelay 的 Git 操作。每次调用使用独立的子进程环境。"""
from __future__ import annotations

import os
import re
import shlex
import stat
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

MAX_SIZE = 10 * 1024 * 1024
OUTPUT = {".venv", "node_modules", "__pycache__", "bin", "obj", "build", "dist",
          ".vs", ".idea", ".gradle", "target", ".pytest_cache", ".next", "out"}
BINARY = {".exe", ".dll", ".obj", ".so", ".dylib", ".pdb", ".o", ".class", ".pyc",
          ".zip", ".7z", ".rar", ".msi", ".dmg", ".tar", ".gz", ".lib", ".a"}


class Stop(Exception):
    """操作不满足继续条件。"""


@dataclass(frozen=True)
class Identity:
    login: str
    filename: str
    protected: frozenset
    github: bool = False

    @property
    def label(self):
        if self.login and not self.filename:
            return "待指定 · " + self.login
        return self.login or ("默认私钥" if self.filename else "系统默认")

    def check(self):
        if self.login and not self.filename:
            raise Stop(f"{self.login} 未配置，请为仓库指定凭证")
        if self.filename and (not Path(self.filename).is_file() or self.filename.lower().endswith(".pub")):
            raise Stop(f"{self.label} 的私钥不可用，请检查凭证")


def linked(path):
    return path.is_symlink() or (os.name == "nt" and path.exists() and
        getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def is_worktree(path):
    # 子模块也使用 .git 文件，但不共享主仓库的 common dir。
    marker = path / ".git"
    if not marker.is_file() or linked(marker):
        return False
    dirs = run(path, "rev-parse", "--path-format=absolute", "--git-dir",
               "--git-common-dir").splitlines()
    return len(dirs) == 2 and Path(dirs[0]) != Path(dirs[1])


def inside_worktree(path):
    return any(is_worktree(p) for p in (path, *path.parents))


def scan(root, *, worktrees=None):
    repos, errors = [], []
    root = Path(root).resolve()
    if inside_worktree(root.parent):
        return repos, errors

    def problem(e):
        errors.append(str(e))
    for base, dirs, files in os.walk(root, onerror=problem):
        path = Path(base)
        if ".git" in files:
            try:
                if is_worktree(path):
                    if worktrees is not None:
                        worktrees.append(path)
                    dirs.clear()
                    continue
            except (Stop, OSError) as exc:
                problem(exc)
                dirs.clear()
        if ".git" in dirs or ".git" in files:
            repos.append(path)
        dirs[:] = sorted(d for d in dirs if d.lower() not in OUTPUT | {".git"}
                         and not linked(path / d))
    return repos, errors


def batch(paths, action, notify, *, reverse=False):
    # 每层并发，避免父子同时写。每项都独立报告错误。
    with ThreadPoolExecutor(max_workers=4) as pool:
        for level in sorted({len(p.parts) for p in paths}, reverse=reverse):
            jobs = {pool.submit(action, p): p for p in paths if len(p.parts) == level}
            for job in as_completed(jobs):
                try:
                    value = job.result()
                except Exception as exc:
                    value = exc
                notify(jobs[job], value)


def github_ssh(private):
    # 仅用于 github.com。向导和命名账号的 Git 传输使用同一份官方主机公钥。
    hosts = Path(__file__).resolve().with_name("github_known_hosts")
    if not hosts.is_file() or linked(hosts):
        raise Stop("缺少 GitHub 主机公钥文件，请完整解压 RepoRelay")
    filename = hosts.as_posix().replace("%", "%%").replace('"', '\\"')
    return ["ssh", "-F", "none", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
            "-o", "StrictHostKeyChecking=yes", "-o", "HostKeyAlgorithms=ssh-ed25519",
            "-o", f'UserKnownHostsFile="{filename}"', "-o", "GlobalKnownHostsFile=none",
            "-o", "UpdateHostKeys=no", "-o", "IdentitiesOnly=yes", "-i", private.as_posix()]


def run(path, *args, key="", index=None, data=b"", optional=False, timeout=180):
    env = {k: v for k, v in os.environ.items() if k not in {
        "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX",
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_ASKPASS"}}
    env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never", LC_ALL="C",
               GIT_LITERAL_PATHSPECS="1" if args[0] == "add" else "0", GIT_OPTIONAL_LOCKS="0", SSH_ASKPASS_REQUIRE="never")
    ssh = "ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=15"
    config = []
    use_github = False
    if isinstance(key, Identity):
        key.check()
        if key.login:
            use_github = key.github
            ssh += " -F none"
            config = ["-c", "url.git@github.com:.insteadOf=https://github.com/"]
        key = key.filename
    if key:
        f = Path(key).resolve()
        if not f.is_file() or f.suffix.lower() == ".pub":
            raise Stop("请选择存在的 SSH 私钥，不能使用 .pub 公钥")
        if use_github:
            ssh = shlex.join(github_ssh(f))
        else:
            ssh += " -o IdentitiesOnly=yes -i " + shlex.quote(f.as_posix())
    env["GIT_SSH_COMMAND"] = ssh
    if index:
        env["GIT_INDEX_FILE"] = str(index)
    try:
        result = subprocess.run(["git", "-c", "submodule.recurse=false", *config, *args], cwd=path,
            env=env, input=data, capture_output=True, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        raise Stop(f"Git {args[0]} 超时，请重新扫描核对结果")
    if result.returncode and not (optional and result.returncode == 1):
        msg = result.stderr.decode(errors="replace") or result.stdout.decode(errors="replace")
        msg = re.sub(r"(https?://)[^/\s]*@", r"\1***@", msg)
        raise Stop(f"Git {args[0]} 失败 · {msg.strip()[:900]}")
    return result.stdout.decode("utf-8").rstrip("\n") if not result.returncode else ""


@dataclass(frozen=True)
class Repo:
    path: Path
    branch: str
    remote: str
    target: str
    url: str
    head: str


def inspect(path, *, pending_url=""):
    meta = path / ".git"
    if linked(path) or path.resolve() != path or linked(meta) or not meta.is_dir():
        raise Stop("子模块、关联工作树、链接或仓库已移动")
    if inside_worktree(path.parent):
        raise Stop("仓库位于关联工作树内，已忽略")
    if run(path, "rev-parse", "--show-prefix"):
        raise Stop("仓库根目录变更")
    for name in ("MERGE_HEAD", "rebase-apply", "rebase-merge", "CHERRY_PICK_HEAD",
                 "BISECT_START", "REVERT_HEAD", "sequencer", "index.lock"):
        if (meta / name).exists():
            raise Stop(f"Git 操作未结束 · {name}")
    ref = run(path, "symbolic-ref", "-q", "HEAD", optional=True)
    if not ref.startswith("refs/heads/"):
        raise Stop("游离 HEAD，请先切换到本地分支")
    branch = ref[11:]
    remote = run(path, "config", "--get", f"branch.{branch}.remote", optional=True)
    merge = run(path, "config", "--get-all", f"branch.{branch}.merge", optional=True)
    if not remote and not merge:
        remote, merge = "origin", ref
    if pending_url and not run(path, "remote") and remote == "origin" and merge == ref:
        head = run(path, "rev-parse", "--verify", "-q", "HEAD", optional=True)
        return Repo(path, branch, remote, branch, pending_url, head)
    if (not remote or remote.startswith(("-", ".")) or not merge.startswith("refs/heads/")
            or "\n" in merge or remote not in run(path, "remote").splitlines()):
        raise Stop("请配置上游分支或 origin")
    url = run(path, "remote", "get-url", "--all", remote)
    pushurl = run(path, "remote", "get-url", "--push", "--all", remote)
    if not url or "\n" in url or url != pushurl or run(
            path, "config", "--bool", f"remote.{remote}.mirror", optional=True) == "true":
        raise Stop("多地址、推拉地址不同或镜像仓库，请单独处理")
    head = run(path, "rev-parse", "--verify", "-q", "HEAD", optional=True)
    return Repo(path, branch, remote, merge[11:], url, head)


def fetch(repo, key, allow_new=False):
    ref = "refs/heads/" + repo.target
    try:
        run(repo.path, "fetch", "--no-tags", "--no-recurse-submodules",
            repo.remote, ref, key=key)
    except Stop as e:
        if allow_new and "couldn't find remote ref" in str(e):
            if not run(repo.path, "ls-remote", "--refs", repo.remote, ref, key=key):
                return ""
        raise
    return run(repo.path, "rev-parse", "--verify", "FETCH_HEAD^{commit}")


def check_children(path, children, tree=None):
    names = [p.relative_to(path).as_posix() for p in children if path in p.parents]
    if not names:
        return
    files = (run(path, "ls-tree", "-z", "-r", "--name-only", tree) if tree
             else run(path, "ls-files", "-z"))
    roots = {s.casefold() for s in names}
    ancestors = {str(p.as_posix()).casefold() for n in names for p in Path(n).parents}
    for name in files.split("\0"):
        parts = name.casefold().split("/")
        if name.casefold() in ancestors or any("/".join(parts[:i]) in roots for i in range(1, len(parts)+1)):
            raise Stop(f"父仓库与子仓库重叠 · {name}")


def guard_worktrees(root, names):
    # 扫描后也可能新建工作树，尤其是被父仓库 .gitignore 忽略的其他仓库工作树。
    checked = set()
    for name in names:
        if not name:
            continue
        p = root / name
        if not p.is_dir():
            p = p.parent
        while p != root and p not in checked and p != p.parent:
            if is_worktree(p):
                raise Stop(f"父仓库变更与关联工作树重叠 · {name}")
            checked.add(p)
            p = p.parent


def pull(repo, children, key=""):
    path = repo.path
    if inspect(path) != repo or not repo.head:
        raise Stop("本地状态变化或尚无提交，请重新扫描")
    check_children(path, children)

    def clean():
        # normal 会把工作树和相邻的普通文件折叠成同一条未跟踪目录记录。
        raw = run(path, "status", "--porcelain", "-z", "--untracked-files=all",
                  "--no-renames", "--ignore-submodules=none")
        for entry in raw.split("\0"):
            if not entry or (entry.startswith("?? ") and entry.endswith("/")
                             and is_worktree(path / entry[3:])):
                continue
            raise Stop("有未提交改动或未跟踪文件，已保留现场")
    clean()
    target = fetch(repo, key)
    check_children(path, children, target)
    left, right = map(int, run(path, "rev-list", "--left-right", "--count",
                              f"{repo.head}...{target}").split())
    if not right:
        return f"本地领先 {left} 个提交" if left else "已是最新"
    if left:
        raise Stop("两端分叉，请手动合并")
    if inspect(path) != repo:
        raise Stop("拉取期间仓库变化")
    clean()
    incoming = run(path, "diff", "--name-only", "--no-renames", "-z", repo.head, target)
    guard_worktrees(path, incoming.split("\0"))
    run(path, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", target)
    if run(path, "rev-parse", "HEAD") != target:
        raise Stop("更新后 HEAD 不匹配，请手动检查")
    return f"已快进 {right} 个提交 · {target[:8]}"


def reason(path, name, deleted, key):
    file = path / name
    lower = file.name.lower()
    if lower.startswith("._") or lower in {".ds_store", "thumbs.db"}:
        return "系统文件"
    if (lower.startswith((".env", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"))
            or lower in {".npmrc", ".netrc", ".git-credentials", "credentials", "credentials.json"}
            or file.suffix.lower() in {".key", ".pem", ".p12", ".pfx", ".ppk"}
            or (file.resolve() in key.protected if isinstance(key, Identity)
                else key and file.resolve() == Path(key).resolve())):
        return "可能含密码或密钥"
    if file.suffix.lower() in BINARY or OUTPUT.intersection(name.lower().split("/")[:-1]):
        return "构建产物或压缩包"
    if deleted:
        return ""
    if linked(file) or file.is_dir() or any(linked(p) for p in file.parents if path in p.parents):
        return "链接或目录"
    if not file.is_file():
        return "非常规文件"
    if file.stat().st_size > MAX_SIZE:
        return "超过 10 MiB"
    with file.open("rb") as stream:
        sample = stream.read(8192)
    if b"PRIVATE KEY-----" in sample or sample.startswith(b"PuTTY-User-Key-File-"):
        return "私钥内容"
    if b"\x00" in sample:
        return "疑似二进制"
    return ""


def paths_input(names):
    return "".join(n + "\0" for n in names).encode()


@dataclass(frozen=True)
class Plan:
    repo: Repo
    upstream: str
    ahead: int
    staged: str
    tree: str
    changes: tuple
    skipped: tuple


def snapshot(repo, children, key, index, upstream, ahead, *, pending_url=""):
    path = repo.path
    check_children(path, children)
    raw = run(path, "status", "--porcelain=v1", "-z", "-uno", "--no-renames",
              "--ignore-submodules=none")
    items = {line[3:]: line[:2] for line in raw.split("\0") if line}
    guard_worktrees(path, items)
    other = run(path, "ls-files", "-z", "--others", "--exclude-standard",
                *["--exclude=" + d + "/" for d in sorted(OUTPUT)], "--exclude=._*")
    for n in other.split("\0"):
        if n and not (n.endswith("/") and is_worktree(path / n)):
            items.setdefault(n, "??")
    ignored = set(run(path, "check-ignore", "--no-index", "--stdin", "-z",
                      data=paths_input(items), optional=True).split("\0")) if items else set()
    changes, skipped = [], []
    for name, xy in sorted(items.items()):
        staged = xy[0] not in " ?"
        if staged and (xy[1] != " " or (xy[0] == "D" and (path / name).exists())):
            raise Stop(f"部分暂存或冲突，请手动处理 · {name}")
        why = ("Git 忽略" if name in ignored else
               reason(path, name, "D" in xy, key))
        if why:
            if staged:
                raise Stop(f"已暂存的排除项 · {name} · {why}")
            skipped.append((name, why))
        else:
            changes.append((name, "删除" if "D" in xy else "新增" if xy in ("??", "A ") else "修改"))
    staged_tree = run(path, "write-tree")
    run(path, "read-tree", repo.head or "--empty", index=index)
    if changes:
        run(path, "add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul",
            data=paths_input(n for n, _ in changes), index=index)
    tree = run(path, "write-tree", index=index)
    if inspect(path, pending_url=pending_url) != repo:
        raise Stop("工作区已变化，请重新扫描")
    return Plan(repo, upstream, ahead, staged_tree, tree, tuple(changes), tuple(skipped))


def preview(repo, children, key=""):
    if inspect(repo.path) != repo:
        raise Stop("仓库已变化，请重新扫描")
    upstream = fetch(repo, key, allow_new=True)
    if upstream and (not repo.head or run(repo.path, "rev-list", "-1", upstream, "--not", repo.head)):
        raise Stop("远端有未整合的提交，请先拉取或手动合并")
    ahead = int(run(repo.path, "rev-list", "--count", repo.head,
                    *(["--not", upstream] if upstream else []))) if repo.head else 0
    with tempfile.TemporaryDirectory() as tmp:
        return snapshot(repo, children, key, Path(tmp) / "index", upstream, ahead)


def publish(plan, children, key, message):
    repo = plan.repo
    path = repo.path
    if inspect(path) != repo:
        raise Stop("分支、提交或远端已变化，请重新扫描")
    if not plan.changes and not plan.ahead:
        return f"无需推送 · 已排除 {len(plan.skipped)} 项"
    if fetch(repo, key, allow_new=True) != plan.upstream:
        raise Stop("远端已更新，请重新预览")
    head = repo.head
    with tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "index"
        current = snapshot(repo, children, key, index, plan.upstream, plan.ahead)
        if current != plan:
            raise Stop("预览后文件或暂存区变化，请重新预览")
        if plan.changes:
            if not message.strip():
                raise Stop("请填写提交说明")
            run(path, "commit", "-m", message, index=index)
            head = run(path, "rev-parse", "HEAD")
            if (run(path, "rev-parse", "HEAD^{tree}") != plan.tree or
                    run(path, "write-tree") != plan.staged):
                raise Stop(f"本地已提交 {head[:8]}，钩子或暂存区变化，请手动核对")
            # 仅同步索引，不检出文件。预览后编辑的工作区内容仍会保留。
            run(path, "read-tree", head)
    updated = inspect(path)
    if (updated.remote, updated.url, updated.branch, updated.target, updated.head) != (
            repo.remote, repo.url, repo.branch, repo.target, head):
        raise Stop("推送前仓库已变化，保留本地提交")
    try:
        ref = "refs/heads/" + repo.target
        run(path, "push", "--no-follow-tags", "--recurse-submodules=no",
            repo.remote, f"{head}:{ref}", key=key)
        tip = run(path, "ls-remote", "--refs", repo.remote, ref, key=key).split()
        if not tip or tip[0] != head:
            raise Stop("远端提交校验未通过")
    except Stop as e:
        raise Stop(f"本地提交 {head[:8]} 已保留 · {e}")
    return f"已推送并核对 {head[:8]} · 排除 {len(plan.skipped)} 项"
