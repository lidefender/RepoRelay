"""RepoRelay 的 Git 操作。每次调用使用独立的子进程环境。"""
from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

MAX_SIZE = 10 * 1024 * 1024
MAX_WORKERS = 8
LOCAL_WORKERS = min(16, max(MAX_WORKERS, (os.cpu_count() or 4) * 2))
NET_WORKERS = 12
IMAGE_EXTENSIONS = {".png", ".apng", ".jpg", ".jpeg", ".jfif", ".gif", ".webp", ".avif",
                    ".bmp", ".tif", ".tiff", ".ico", ".icns", ".heic", ".heif", ".svg", ".svgz"}
OUTPUT = {".venv", "node_modules", "__pycache__", "bin", "obj", "build", "dist",
          ".vs", ".idea", ".gradle", "target", ".pytest_cache", ".next", "out"}
BINARY = {".exe", ".dll", ".obj", ".so", ".dylib", ".pdb", ".o", ".class", ".pyc",
          ".zip", ".7z", ".rar", ".msi", ".dmg", ".tar", ".gz", ".lib", ".a"}


class Stop(Exception):
    """操作不满足继续条件。"""


class MergeConflict(Stop):
    """保留原生 Git 合并状态，交由用户解决。"""


class MergePending(Stop):
    """MERGE_HEAD 仍存在但无未合并项，等待完成合并提交。"""


class NoRemote(Stop):
    """本地仓库尚未配置任何远端。"""


@dataclass(frozen=True)
class AbortResult:
    head: str
    backup_dir: Path | None
    backed_up: tuple[str, ...]
    restored: tuple[str, ...]


def _find_vscode_command():
    """定位 VS Code 可执行命令，避免 Windows 直接以 shell=False 执行 .cmd。"""
    if os.name == "nt":
        candidates = []
        which_code = shutil.which("code")
        if which_code:
            p = Path(which_code)
            if p.suffix.lower() == ".exe":
                return [str(p)]
            exe_near = p.parent.parent / "Code.exe"
            if exe_near.is_file():
                return [str(exe_near)]
            candidates.append(p)
        local_app = os.environ.get("LOCALAPPDATA", "")
        prog_files = os.environ.get("PROGRAMFILES", "")
        for base in (local_app, prog_files):
            if not base:
                continue
            for rel in (
                Path("Programs/Microsoft VS Code/Code.exe"),
                Path("Microsoft VS Code/Code.exe"),
            ):
                exe = Path(base) / rel
                if exe.is_file():
                    return [str(exe)]
        if candidates:
            cmd_path = candidates[0]
            if cmd_path.suffix.lower() in (".cmd", ".bat"):
                return ["cmd.exe", "/d", "/c", str(cmd_path)]
            return [str(cmd_path)]
        return None

    which_code = shutil.which("code")
    if which_code:
        return [which_code]
    if sys.platform == "darwin":
        for app_path in (
            Path("/Applications/Visual Studio Code.app"),
            Path.home() / "Applications" / "Visual Studio Code.app",
        ):
            cli = app_path / "Contents/Resources/app/bin/code"
            if cli.is_file():
                return [str(cli)]
            if app_path.is_dir():
                return ["open", "-a", str(app_path)]
    return None


def open_in_vscode(path):
    """用 VS Code 打开指定目录（跨平台，无 shell=True）。"""
    target = Path(path)
    if not target.is_dir() or linked(target):
        raise Stop(f"目录不可用或为链接，无法在 VS Code 中打开：{target}")
    cmd = _find_vscode_command()
    if not cmd:
        raise Stop("未检测到 VS Code（code 命令），请先安装或手动打开该目录")
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        subprocess.Popen(
            [*cmd, str(target)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    except (OSError, ValueError) as exc:
        raise Stop(f"启动 VS Code 失败：{exc}") from exc


def open_in_file_manager(path):
    """在系统文件管理器（资源管理器 / Finder / 文件管理器）中打开目录（无 shell=True）。"""
    if not path or not isinstance(path, (str, os.PathLike)):
        raise Stop("目录路径无效")
    target = Path(path)
    if not target.is_dir() or linked(target):
        raise Stop(f"目录不可用或为链接，无法打开：{target}")
    target_str = os.path.abspath(target)
    if os.name == "nt":
        cmd = ["explorer.exe", target_str]
    elif sys.platform == "darwin":
        cmd = ["open", target_str]
    else:
        opener = shutil.which("xdg-open")
        if not opener:
            raise Stop("未检测到 xdg-open，请手动打开该目录")
        cmd = [opener, target_str]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
    except (OSError, ValueError) as exc:
        raise Stop(f"打开文件管理器失败：{exc}") from exc


def _has_internal_link(root: Path, rel: str) -> bool:
    cur = root
    for part in Path(rel).parts:
        cur = cur / part
        if cur.exists() and linked(cur):
            return True
    return False


def _unique_backup_dir(git_dir: Path) -> Path:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    candidate = git_dir / f"reporelay-merge-backup-{stamp}"
    idx = 2
    while candidate.exists():
        candidate = git_dir / f"reporelay-merge-backup-{stamp}-{idx}"
        idx += 1
    return candidate


def safe_abort_merge(repo_path) -> AbortResult:
    """安全放弃合并：备份冲突与已改文件，绝不执行 reset --hard / clean -fd，并恢复非冲突未提交改动。"""
    path = Path(repo_path)
    if not path.is_dir() or linked(path):
        raise Stop(f"仓库目录不可用或为链接：{path}")

    merge_head_raw = run(path, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD").rstrip("\r\n")
    merge_head_path = Path(merge_head_raw) if Path(merge_head_raw).is_absolute() else (path / merge_head_raw)
    if not merge_head_path.exists():
        raise Stop("当前仓库不在合并冲突状态（未找到 MERGE_HEAD）")

    git_dir_raw = run(path, "rev-parse", "--path-format=absolute", "--git-dir").rstrip("\r\n")
    git_dir = Path(git_dir_raw) if Path(git_dir_raw).is_absolute() else (path / git_dir_raw)
    head_before = run(path, "rev-parse", "--verify", "HEAD")

    raw_status = run(path, "status", "--porcelain=v1", "-z", "-uno",
                     "--no-renames", "--ignore-submodules=none")
    unmerged_codes = {"DD", "AU", "UD", "UA", "DU", "AA", "UU"}
    conflicted: set[str] = set()
    non_conflict_dirty: list[str] = []
    to_backup: list[str] = []
    for entry in raw_status.split("\0"):
        if not entry or len(entry) < 4:
            continue
        xy = entry[:2]
        rel = entry[3:]
        if xy in unmerged_codes:
            conflicted.add(rel)
            to_backup.append(rel)
        elif xy[0] != " " or xy[1] != " ":
            non_conflict_dirty.append(rel)
            to_backup.append(rel)

    backup_dir: Path | None = None
    backed_up: list[str] = []
    backed_up_non_conflict: list[str] = []
    backup_items: list[tuple[str, Path]] = []
    for rel in dict.fromkeys(to_backup):
        if _has_internal_link(path, rel):
            continue
        src = path / rel
        if src.is_file() and not linked(src):
            backup_items.append((rel, src))

    if backup_items:
        candidate = _unique_backup_dir(git_dir)
        try:
            candidate.mkdir(parents=True, exist_ok=True)
            if os.name != "nt":
                os.chmod(candidate, 0o700)
            for rel, src in backup_items:
                dst = candidate / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                if os.name != "nt":
                    os.chmod(dst, 0o600)
                backed_up.append(rel)
                if rel in non_conflict_dirty:
                    backed_up_non_conflict.append(rel)
            backup_dir = candidate
        except OSError as exc:
            raise Stop(f"放弃合并前备份失败，已中止（未改动工作区）：{exc}") from exc

    try:
        run(path, "merge", "--abort")
    except Stop as exc:
        bak_note = f"；备份已保存在 {backup_dir}" if backup_dir else ""
        raise Stop(f"放弃合并失败，已保留现场未强行重置{bak_note}：{exc}") from exc

    if merge_head_path.exists():
        raise Stop("执行放弃合并后仍存在 MERGE_HEAD，请手动检查仓库状态")
    head_after = run(path, "rev-parse", "--verify", "HEAD")
    if head_after != head_before:
        raise Stop(f"放弃合并后 HEAD 发生变化（原 {head_before[:8]} → 现 {head_after[:8]}），请核对")

    restored: list[str] = []
    if backup_dir is not None:
        for rel in backed_up_non_conflict:
            bak_file = backup_dir / rel
            dst_file = path / rel
            if not bak_file.is_file() or _has_internal_link(path, rel):
                continue
            bak_bytes = bak_file.read_bytes()
            if not dst_file.is_file() or dst_file.read_bytes() != bak_bytes:
                dst_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(bak_file, dst_file)
                restored.append(rel)

    return AbortResult(
        head=head_after,
        backup_dir=backup_dir,
        backed_up=tuple(backed_up),
        restored=tuple(restored),
    )


def finish_merge(repo_path) -> str:
    """完成已解决冲突的合并提交（要求无 unmerged 项、MERGE_MSG 非空、无残留冲突标记）。"""
    path = Path(repo_path)
    if not path.is_dir() or linked(path):
        raise Stop(f"仓库目录不可用或为链接：{path}")

    merge_head_raw = run(path, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD").rstrip("\r\n")
    merge_head_path = Path(merge_head_raw) if Path(merge_head_raw).is_absolute() else (path / merge_head_raw)
    if not merge_head_path.exists():
        raise Stop("当前仓库不在合并状态（未找到 MERGE_HEAD）")

    stages = run(path, "ls-files", "--unmerged", "-z")
    names = dict.fromkeys(row.split("\t", 1)[1] for row in stages.split("\0") if row)
    if names:
        raise MergeConflict("合并冲突 · " + "、".join(names))

    # 校验 MERGE_MSG 存在且含有效非注释行
    merge_msg_raw = run(path, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_MSG").rstrip("\r\n")
    merge_msg_path = Path(merge_msg_raw) if Path(merge_msg_raw).is_absolute() else (path / merge_msg_raw)
    if not merge_msg_path.is_file() or linked(merge_msg_path):
        raise Stop("缺少有效的合并提交说明（MERGE_MSG），请先手动检查并提交")
    msg_lines = [
        ln for ln in merge_msg_path.read_text(encoding="utf-8", errors="replace").splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]
    if not msg_lines:
        raise Stop("合并提交说明为空（MERGE_MSG），请先手动填写并执行 git merge --continue")

    # 扫描已修改/已暂存跟踪文本文件是否仍有残留冲突标记
    raw_status = run(path, "status", "--porcelain=v1", "-z", "-uno",
                     "--no-renames", "--ignore-submodules=none")
    marker_hits = []
    for entry in raw_status.split("\0"):
        if not entry or len(entry) < 4:
            continue
        rel = entry[3:]
        if _has_internal_link(path, rel):
            continue
        fp = path / rel
        if not fp.is_file() or linked(fp):
            continue
        try:
            if fp.stat().st_size > MAX_SIZE:
                continue
            blob = fp.read_bytes()
        except OSError:
            continue
        if b"\x00" in blob:
            continue
        text = blob.decode("utf-8", errors="replace")
        has_start = has_end = False
        for line in text.splitlines():
            if line.startswith(("<<<<<<< ", "||||||| ")):
                has_start = True
            elif line.startswith(">>>>>>> "):
                has_end = True
        if has_start or has_end:
            marker_hits.append(rel)
    if marker_hits:
        raise Stop("检测到残留冲突标记，请先清理后再完成合并 · " + "、".join(marker_hits))

    try:
        run(path, "-c", "core.editor=true", "merge", "--continue")
    except Stop as exc:
        raise Stop(f"完成合并失败，已保留现场 · {exc}") from exc

    if merge_head_path.exists():
        raise Stop("完成合并后仍存在 MERGE_HEAD，请手动检查仓库状态")
    return run(path, "rev-parse", "--verify", "HEAD")


def merge_issue(path, cause=None):
    stages = run(path, "ls-files", "--unmerged", "-z")
    names = dict.fromkeys(row.split("\t", 1)[1] for row in stages.split("\0") if row)
    if names:
        return MergeConflict("合并冲突 · " + "、".join(names))
    detail = f" · {cause}" if cause else ""
    return MergePending("合并待提交，请核对后执行 git merge --continue" + detail)


@dataclass(frozen=True)
class Identity:
    login: str
    filename: str
    protected: frozenset
    github: bool = False
    gh: bool = False
    transport: str = "ssh"

    @property
    def effective_transport(self):
        if not self.login:
            return "ssh"
        if self.transport == "gh" and self.gh:
            return "gh"
        if self.filename:
            return "ssh"
        if self.gh:
            return "gh"
        return ""

    @property
    def label(self):
        if self.login and not self.filename and not self.gh:
            return "待指定 · " + self.login
        if self.login:
            if self.filename and self.gh:
                return f"{self.login} ({'gh' if self.effective_transport == 'gh' else 'SSH'})"
            if self.gh:
                return f"{self.login} (gh)"
            return self.login
        return "默认私钥" if self.filename else "系统默认"

    def check(self):
        if self.login and not self.filename and not self.gh:
            raise Stop(f"{self.login} 未配置，请为仓库指定凭证")
        if self.effective_transport == "gh":
            if not self.github:
                raise Stop("gh 登录凭证仅适用于标准 github.com 仓库")
            return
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


def scan(root, *, worktrees=None, cancelled=None, stamps=None, on_repo=None):
    # 扫描时顺带记录普通工作区文件变化。嵌套仓库独立计入，父仓记录边界。
    owners = {}
    repos, errors = [], []
    root = Path(root).resolve()
    if inside_worktree(root.parent):
        return repos, errors

    def problem(e):
        errors.append(str(e))
    for base, dirs, files in os.walk(root, onerror=problem):
        if cancelled and cancelled():
            break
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
        is_repo = ".git" in dirs or ".git" in files
        if is_repo:
            repos.append(path)
        parent = owners.pop(path, None)
        owner = path if is_repo else parent
        if stamps is not None and owner:
            if parent and is_repo:
                stamps[parent].update(os.fsencode(path) + b"\0nested")
            if is_repo:
                stamps[path] = hashlib.blake2b(digest_size=16)
            digest = stamps[owner]
            for name in sorted(dirs + files):
                if cancelled and cancelled():
                    return repos, errors
                if name == ".git":
                    continue
                filename = os.path.join(base, name)
                try:
                    info = os.lstat(filename)
                    digest.update(os.fsencode(filename) + b"\0")
                    digest.update(str((info.st_mode, info.st_ino, info.st_size,
                                       info.st_mtime_ns, info.st_ctime_ns)).encode())
                except OSError:
                    digest.update(os.urandom(16))
        if on_repo and is_repo:
            on_repo(path)
        dirs[:] = sorted(d for d in dirs if d.lower() not in OUTPUT | {".git"}
                         and not linked(path / d))
        if stamps is not None and owner:
            for name in dirs:
                owners[path / name] = owner
    return repos, errors


def batch(paths, action, notify, *, reverse=False, workers=MAX_WORKERS, cancelled=None, independent=False):
    # 仅在存在真实父子包含关系的仓库间串行，其余同级、深层及外部仓库全部并行。
    ordered = list(dict.fromkeys(paths))
    if not ordered:
        return
    path_set = set(ordered)
    remaining = {}
    dependents = {p: [] for p in ordered}
    for p in ordered:
        ancestors = [] if independent else [a for a in p.parents if a in path_set]
        if reverse:
            remaining.setdefault(p, 0)
            for a in ancestors:
                remaining[a] = remaining.get(a, 0) + 1
                dependents[p].append(a)
        else:
            remaining[p] = len(ancestors)
            for a in ancestors:
                dependents[a].append(p)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        ready = [p for p in reversed(ordered) if remaining[p] == 0]
        pending = {}
        while ready or pending:
            if cancelled and cancelled():
                return
            while ready and len(pending) < workers:
                p = ready.pop()
                pending[pool.submit(action, p)] = p
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for job in done:
                p = pending.pop(job)
                try:
                    value = job.result()
                except Exception as exc:
                    value = exc
                notify(p, value)
                for child in dependents[p]:
                    remaining[child] -= 1
                    if remaining[child] == 0:
                        ready.append(child)


def resource_path(name):
    """返回随源码或打包目录附带的资源文件路径。"""
    base = (Path(sys._MEIPASS) if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS")
            else Path(__file__).resolve().parent)
    return base / name


def github_ssh(private):
    # 仅用于 github.com。向导和命名账号的 Git 传输使用同一份官方主机公钥。
    hosts = resource_path("github_known_hosts")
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
        "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_ASKPASS",
        "GIT_EDITOR", "VISUAL", "EDITOR"}}
    env.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never", LC_ALL="C",
               GIT_LITERAL_PATHSPECS="1" if args[0] == "add" else "0", GIT_OPTIONAL_LOCKS="0", SSH_ASKPASS_REQUIRE="never")
    ssh = "ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=15"
    config = []
    use_github = False
    secret_token = ""
    if isinstance(key, Identity):
        key.check()
        if key.login and key.effective_transport == "gh":
            import github_projects
            secret_token = github_projects.token_for(key.login)
            gh_exe = github_projects.gh_executable() or "gh"
            gh_cmd = shlex.quote(Path(gh_exe).as_posix())
            for var in ("GITHUB_TOKEN", "GH_DEBUG"):
                env.pop(var, None)
            env["GH_TOKEN"] = secret_token
            config = [
                "-c", "credential.helper=",
                "-c", "credential.https://github.com.helper=",
                "-c", f"credential.https://github.com.helper=!{gh_cmd} auth git-credential",
                "-c", "url.https://github.com/.insteadOf=git@github.com:",
                "-c", "url.https://github.com/.insteadOf=ssh://git@github.com:",
                "-c", "url.https://github.com/.insteadOf=ssh://git@ssh.github.com:443/",
            ]
            key = ""
        else:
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
        if secret_token:
            msg = msg.replace(secret_token, "***")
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


_REWRITE_RE = re.compile(r"(?i)(?:insteadof|^\s*\[(?:include|remote\b|branch\b|url\b))", re.M)
_HEX_OID_RE = re.compile(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}")
_HEADER_RE = re.compile(r'^\[\s*([A-Za-z][A-Za-z0-9-]*)(?:\s+"([^"\\]*)")?\s*\]$')
_KV_RE = re.compile(r'^([A-Za-z][A-Za-z0-9-]*)(?:\s*=\s*(.*))?$')
_SYSTEM_CONFIG_HINT = None


def _system_config_paths():
    global _SYSTEM_CONFIG_HINT
    if _SYSTEM_CONFIG_HINT is None:
        paths = []
        if os.name == "nt":
            program_data = os.environ.get("ProgramData") or os.environ.get("PROGRAMDATA")
            if program_data:
                paths.append(Path(program_data) / "Git" / "config")
            git_exe = shutil.which("git")
            if git_exe:
                exe = Path(git_exe).resolve()
                for up in (exe.parent.parent, exe.parent.parent.parent):
                    candidate = up / "etc" / "gitconfig"
                    if candidate not in paths:
                        paths.append(candidate)
        else:
            paths.append(Path("/etc/gitconfig"))
        _SYSTEM_CONFIG_HINT = tuple(paths)
    return _SYSTEM_CONFIG_HINT


def _global_config_has_rewrites():
    raw_count = os.environ.get("GIT_CONFIG_COUNT", "")
    if raw_count and raw_count != "0":
        return True
    if os.environ.get("GIT_CONFIG_PARAMETERS") or os.environ.get("GIT_CONFIG"):
        return True
    candidates = []
    if "GIT_CONFIG_GLOBAL" in os.environ:
        val = os.environ["GIT_CONFIG_GLOBAL"]
        if val and val != os.devnull:
            candidates.append(Path(val))
    else:
        candidates.append(Path.home() / ".gitconfig")
        xdg = os.environ.get("XDG_CONFIG_HOME")
        candidates.append((Path(xdg) if xdg else Path.home() / ".config") / "git" / "config")
    no_system = os.environ.get("GIT_CONFIG_NOSYSTEM", "").lower()
    if no_system not in ("1", "true", "yes"):
        if "GIT_CONFIG_SYSTEM" in os.environ:
            val = os.environ["GIT_CONFIG_SYSTEM"]
            if val and val != os.devnull:
                candidates.append(Path(val))
        else:
            candidates.extend(_system_config_paths())
    for cfg in candidates:
        if not cfg.exists():
            continue
        if linked(cfg) or not cfg.is_file():
            return True
        try:
            text = cfg.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return True
        if _REWRITE_RE.search(text):
            return True
    return False


_GIT_CONFIG_ESCAPES = {"\\": "\\", '"': '"', "n": "\n", "t": "\t", "b": "\b"}


def _parse_git_value(raw):
    """按 Git 配置值语法解码引号与转义；遇到未知转义或不安全值返回 None 交由原生 git。"""
    text = raw.strip()
    parts, spaces = [], []
    quoted = False
    i = 0
    while i < len(text):
        ch = text[i]
        if quoted:
            if ch == '"':
                quoted = False
            elif ch == "\\":
                i += 1
                if i >= len(text) or text[i] not in _GIT_CONFIG_ESCAPES:
                    return None
                parts.append(_GIT_CONFIG_ESCAPES[text[i]])
            else:
                parts.append(ch)
            i += 1
            continue
        if ch == '"':
            parts.extend(spaces)
            spaces = []
            quoted = True
        elif ch in "#;":
            break
        elif ch in " \t":
            spaces.append(ch)
        elif ch == "\\":
            i += 1
            if i >= len(text) or text[i] not in _GIT_CONFIG_ESCAPES:
                return None
            parts.extend(spaces)
            spaces = []
            parts.append(_GIT_CONFIG_ESCAPES[text[i]])
        else:
            parts.extend(spaces)
            spaces = []
            parts.append(ch)
        i += 1
    if quoted:
        return None
    value = "".join(parts)
    if any(ord(c) < 0x20 for c in value):
        return None
    return value


def _parse_git_config(text):
    """解析常规 .git/config；支持 Git 引号与转义（含 Windows 路径），其他复杂语法返回 None 交由原生 git。"""
    parsed = {}
    current = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if (len(line) - len(line.rstrip("\\"))) % 2:
            return None
        if line.startswith("["):
            match = _HEADER_RE.match(line)
            if not match:
                return None
            sec = match.group(1).lower()
            sub = match.group(2) or ""
            if sec in ("include", "includeif", "url", "extensions"):
                return None
            current = (sec, sub)
            parsed.setdefault(current, {})
            continue
        if current is None:
            return None
        match = _KV_RE.match(line)
        if not match:
            return None
        key = match.group(1).lower()
        if key in ("insteadof", "pushinsteadof"):
            return None
        raw_val = match.group(2)
        if raw_val is None:
            val = "true"
        else:
            val = _parse_git_value(raw_val)
            if val is None:
                return None
        parsed[current].setdefault(key, []).append(val)
    return parsed


def _read_ref_hash(meta, ref):
    parts = ref.split("/")
    if any(not part or part in (".", "..") for part in parts):
        return None
    cur = meta
    for part in parts:
        cur = cur / part
        if linked(cur):
            return None
    if cur.is_file():
        try:
            text = cur.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return None
        if _HEX_OID_RE.fullmatch(text):
            return text.lower()
        return None
    if cur.exists():
        return None
    packed = meta / "packed-refs"
    if linked(packed):
        return None
    if packed.is_file():
        try:
            content = packed.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        for line in content.splitlines():
            if not line or line.startswith(("#", "^")):
                continue
            fields = line.split(" ", 1)
            if len(fields) == 2 and fields[1] == ref:
                return fields[0].lower() if _HEX_OID_RE.fullmatch(fields[0]) else None
    return ""


class ScanCache:
    """每次扫描独享。只缓存普通配置，引用内容、操作标记与工作区每轮核对。"""

    def __init__(self, previous):
        self.previous = previous
        self.entries = {}
        self.stamps = {}
        self.rewrites = _global_config_has_rewrites()

    def snapshot(self):
        # 首行可能早于子目录遍历结束，统一在遍历完成后保存工作区摘要。
        return {path: (key, repo, self.stamps[path].digest())
                for path, (key, repo) in self.entries.items()}


def _inspect_fast(path, meta, *, pending_url="", cache=None):
    if (meta / "commondir").exists() or (cache.rewrites if cache else _global_config_has_rewrites()):
        return None
    head_file = meta / "HEAD"
    cfg_file = meta / "config"
    if linked(head_file) or not head_file.is_file() or linked(cfg_file) or not cfg_file.is_file():
        return None
    try:
        head_text = head_file.read_text(encoding="utf-8").strip()
        cfg_text = cfg_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if head_text.startswith("ref: "):
        ref = head_text[5:].strip()
        if not ref.startswith("refs/heads/"):
            raise Stop("游离 HEAD，请先切换到本地分支")
        branch = ref[11:]
    elif _HEX_OID_RE.fullmatch(head_text):
        raise Stop("游离 HEAD，请先切换到本地分支")
    else:
        return None
    if cache is not None:
        try:
            index = (meta / "index").stat()
            index_key = (index.st_ino, index.st_size, index.st_mtime_ns, index.st_ctime_ns)
        except FileNotFoundError:
            index_key = None
        except OSError:
            return None
        key = (meta.stat().st_ino, head_text, cfg_text, index_key)
        old = cache.previous.get(path)
        if (old and old[0] == key and old[2] == cache.stamps[path].digest()
                and _read_ref_hash(meta, ref) == old[1].head):
            cache.entries[path] = (key, old[1])
            return old[1]
    cfg = _parse_git_config(cfg_text)
    if cfg is None:
        return None
    core = cfg.get(("core", ""), {})
    if "worktree" in core:
        return None
    bare_vals = core.get("bare", [])
    if bare_vals and bare_vals[-1].lower() != "false":
        return None
    fmt_vals = core.get("repositoryformatversion", [])
    if fmt_vals and fmt_vals[-1] not in ("0", "1"):
        return None
    head = _read_ref_hash(meta, ref)
    if head is None:
        return None
    branch_cfg = cfg.get(("branch", branch), {})
    remote_vals = branch_cfg.get("remote", [])
    merge_vals = branch_cfg.get("merge", [])
    remote = remote_vals[-1] if remote_vals else ""
    merge = "\n".join(merge_vals)
    if not remote and not merge:
        remote, merge = "origin", ref
    has_remotes = any(sec == "remote" and sub for sec, sub in cfg)
    if pending_url and not has_remotes and remote == "origin" and merge == ref:
        return Repo(path, branch, remote, branch, pending_url, head)
    if (not remote or remote.startswith(("-", ".")) or not merge.startswith("refs/heads/")
            or "\n" in merge or "\n" in remote):
        raise Stop("请配置上游分支或 origin")
    remote_cfg = cfg.get(("remote", remote))
    if remote_cfg is None:
        if not has_remotes and remote == "origin" and merge == ref:
            raise NoRemote("请配置上游分支或 origin")
        return None
    if "mirror" in remote_cfg or "pushurl" in remote_cfg:
        return None
    urls = remote_cfg.get("url", [])
    if len(urls) != 1 or not urls[0]:
        return None
    repo = Repo(path, branch, remote, merge[11:], urls[0], head)
    if cache is not None:
        cache.entries[path] = (key, repo)
    return repo


def inspect(path, *, pending_url="", scan_cache=None):
    meta = path / ".git"
    if linked(path) or path.resolve() != path or linked(meta) or not meta.is_dir():
        raise Stop("子模块、关联工作树、链接或仓库已移动")
    if inside_worktree(path.parent):
        raise Stop("仓库位于关联工作树内，已忽略")
    # 扫描时批量读取标志，避免每个标志一次系统调用。
    markers = {n.casefold() for n in os.listdir(meta)} if scan_cache is not None else None
    for name in ("MERGE_HEAD", "rebase-apply", "rebase-merge", "CHERRY_PICK_HEAD",
                 "BISECT_START", "REVERT_HEAD", "sequencer", "index.lock"):
        if (markers is None or name.casefold() in markers) and (meta / name).exists():
            if name == "MERGE_HEAD":
                raise merge_issue(path)
            raise Stop(f"Git 操作未结束 · {name}")
    fast = _inspect_fast(path, meta, pending_url=pending_url, cache=scan_cache)
    if fast is not None:
        return fast
    # 同一次查询中读取根目录前缀和 HEAD。尚无提交时 -q 返回 1，单独核对前缀。
    info = run(path, "rev-parse", "--show-prefix", "--verify", "-q", "HEAD", optional=True)
    prefix, _, head = info.rpartition("\n")
    if prefix or (not info and run(path, "rev-parse", "--show-prefix")):
        raise Stop("仓库根目录变更")
    ref = run(path, "symbolic-ref", "-q", "HEAD", optional=True)
    if not ref.startswith("refs/heads/"):
        raise Stop("游离 HEAD，请先切换到本地分支")
    branch = ref[11:]
    # 不读取不相关的凭证配置。Git 对单值取最后一项，多值 merge 必须全部检查。
    settings = {}
    raw = run(path, "config", "--null", "--get-regexp",
              r"^(branch\..*\.(remote|merge)|remote\..*\.mirror)$", optional=True)
    for record in raw.split("\0"):
        if record:
            name, _, value = record.partition("\n")
            settings.setdefault(name, []).append(value)
    remote = settings.get(f"branch.{branch}.remote", [""])[-1]
    merge = "\n".join(settings.get(f"branch.{branch}.merge", []))
    if not remote and not merge:
        remote, merge = "origin", ref
    if pending_url and not run(path, "remote") and remote == "origin" and merge == ref:
        return Repo(path, branch, remote, branch, pending_url, head)
    if (not remote or remote.startswith(("-", ".")) or not merge.startswith("refs/heads/")
            or "\n" in merge or "\n" in remote):
        raise Stop("请配置上游分支或 origin")
    # get-url 同时验证远端存在，保留 Git 对 insteadOf 和 pushInsteadOf 的展开。
    try:
        url = run(path, "remote", "get-url", "--all", remote)
    except Stop as exc:
        if "No such remote" in str(exc):
            if not run(path, "remote") and remote == "origin" and merge == ref:
                raise NoRemote("请配置上游分支或 origin") from exc
            raise Stop("请配置上游分支或 origin") from exc
        raise
    pushurl = run(path, "remote", "get-url", "--push", "--all", remote)
    mirror = f"remote.{remote}.mirror"
    if not url or "\n" in url or url != pushurl or (
            mirror in settings and run(path, "config", "--bool", mirror) == "true"):
        raise Stop("多地址、推拉地址不同或镜像仓库，请单独处理")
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
    notes = []
    with tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "index"
        plan = snapshot(repo, children, key, index, "", 0)
        if plan.changes:
            message = datetime.now().strftime("RepoRelay 拉取前快照 %Y-%m-%d %H:%M:%S")
            head = commit_snapshot(plan, index, message)
            repo = replace(repo, head=head)
            notes.append(f"本地快照 {head[:8]}（{len(plan.changes)} 项）")
        if plan.skipped:
            notes.append(f"跳过 {len(plan.skipped)} 项")
    prefix = "".join(note + " · " for note in notes)
    try:
        # 无提交时 snapshot 已在返回前复核，提交后还需检查钩子与索引操作。
        if plan.changes and inspect(path) != repo:
            raise Stop("快照后仓库状态变化，请重新扫描")
        target = fetch(repo, key)
        result, _ = integrate(repo, target, children)
        return prefix + result
    except (MergeConflict, MergePending) as exc:
        raise type(exc)(prefix + str(exc)) from exc
    except (Stop, OSError) as exc:
        raise Stop(prefix + str(exc)) from exc


def integrate(repo, target, children):
    path = repo.path
    if inspect(path) != repo:
        raise Stop("拉取期间仓库变化，请重新扫描")
    check_children(path, children, target)
    if repo.head == target:
        return "已是最新", target
    left, right = map(int, run(path, "rev-list", "--left-right", "--count",
                              f"{repo.head}...{target}").split())
    if not right:
        return (f"本地领先 {left} 个提交" if left else "已是最新"), repo.head
    if left and not run(path, "merge-base", repo.head, target, optional=True):
        raise Stop("两端没有共同历史，未自动合并，请核对远端和分支")

    # 即使是分叉合并也不能把被忽略的本机文件覆盖掉。
    incoming = run(path, "diff", "--name-status", "--no-renames", "-z",
                   repo.head, target).split("\0")
    guard_worktrees(path, incoming[1::2])
    for kind, name in zip(incoming[::2], incoming[1::2]):
        if kind != "A":
            continue
        if os.path.lexists(path / name):
            raise Stop(f"远端新增路径与本地文件重叠 · {name}")
        for parent in Path(name).parents:
            if parent != Path(".") and os.path.lexists(path / parent) and (
                    linked(path / parent) or not (path / parent).is_dir()):
                raise Stop(f"远端新增路径与本地文件重叠 · {parent}")
    if run(path, "status", "--porcelain", "-z", "-uno", "--ignore-submodules=none"):
        raise Stop("快照后暂存区或已跟踪文件仍有变化，已保留现场")
    if inspect(path) != repo:
        raise Stop("合并前仓库变化，请重新扫描")
    # 禁用自动复用历史冲突解法，避免仓库自定义选项把冲突静默处理。
    try:
        run(path, "-c", "rerere.enabled=false", "-c", f"branch.{repo.branch}.mergeOptions=",
            "merge", "--ff" if left else "--ff-only", "--no-edit", "--commit",
            "--no-autostash", "--no-overwrite-ignore", "--no-rerere-autoupdate", target)
    except Stop as exc:
        if (path / ".git/MERGE_HEAD").exists():
            raise merge_issue(path, exc) from exc
        raise
    head = run(path, "rev-parse", "HEAD")
    if left:
        parents = run(path, "show", "-s", "--format=%P", head).split()
        if parents != [repo.head, target]:
            raise Stop("合并提交的父节点不匹配，请手动核对")
        return f"已合并远端 {right} 个提交 · {head[:8]}", head
    if head != target:
        raise Stop("更新后 HEAD 不匹配，请手动检查")
    return f"已快进 {right} 个提交 · {target[:8]}", head


def reason(path, name, deleted, key):
    file = path / name
    lower = file.name.lower()
    if lower.startswith("._") or lower in {".ds_store", "thumbs.db"}:
        return "系统文件"
    if (lower.startswith((".env", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"))
            or lower in {".npmrc", ".netrc", ".git-credentials", "credentials", "credentials.json",
                         ".credentials.yaml", ".credentials.yml"}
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
    # 图片仅豁免二进制判断，仍须通过上面的大小、路径和私钥检查。
    if b"\x00" in sample and file.suffix.lower() not in IMAGE_EXTENSIONS:
        return "疑似二进制"
    return ""


def ssh_url(url):
    match = re.fullmatch(r"(?:https://github\.com/|ssh://git@github\.com/|ssh://git@ssh\.github\.com:443/|git@github\.com:)"
                         r"([\w-]+/[\w.-]+?)(?:\.git)?/?", url, re.I)
    return f"git@github.com:{match[1]}.git" if match else url


def code_tracked_dirs(repo):
    """按远端识别 code，用已提交的目录作为基准，避免暂存区扩大同步范围。"""
    if ssh_url(repo.url).casefold() != "git@github.com:lidefender/code.git":
        return None
    if not repo.head:
        return set()
    names = run(repo.path, "ls-tree", "--name-only", "-d", "-z", repo.head)
    return set(filter(None, names.split("\0")))


@dataclass(frozen=True)
class LocalFolder:
    path: Path
    ignored: bool


def local_folders(repo, tracked):
    if tracked is None:
        return []
    names = sorted(p.name + "/" for p in repo.path.iterdir()
                   if p.name not in tracked and p.name.lower() not in OUTPUT | {".git"}
                   and not linked(p) and p.is_dir() and not os.path.lexists(p / ".git"))
    if not names:
        return []
    ignored = set(run(repo.path, "check-ignore", "--no-index", "--stdin", "-z",
                      data=paths_input(names), optional=True).split("\0"))
    return [LocalFolder(repo.path / n, n in ignored) for n in names]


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
    behind: int = 0
    dirty: bool = False


def _untracked_scope(tracked):
    return [] if tracked is None else [
        "--", ":(top,glob)*", *(":(top,literal)" + d + "/" for d in sorted(tracked))
    ]


def _untracked(repo, tracked):
    path = repo.path
    other = run(path, "ls-files", "-z", "--others", "--exclude-standard",
                *["--exclude=" + d + "/" for d in sorted(OUTPUT)], "--exclude=._*",
                *_untracked_scope(tracked))
    names = []
    for n in other.split("\0"):
        if tracked is not None and "/" in n and n.split("/", 1)[0] not in tracked:
            continue
        if n and not (n.endswith("/") and is_worktree(path / n)):
            names.append(n)
    return names


def _omitted(repo, tracked, children):
    """列出未跟踪但被排除的 Git 忽略项与构建目录，供预览逐仓展示原因。"""
    path = repo.path
    scope = _untracked_scope(tracked)
    child_rels = [p.relative_to(path).as_posix() for p in children if path in p.parents]

    def in_children(name):
        bare = name.rstrip("/")
        return any(bare == rel or bare.startswith(rel + "/") for rel in child_rels)

    def out_of_code_scope(name):
        if tracked is None or "/" not in name:
            return False
        top = name.split("/", 1)[0]
        if top in tracked:
            return False
        # 只保留新顶层目录本身，不展开其内部未跟踪内容。
        return not (name.endswith("/") and name.count("/") == 1)

    pairs = {}
    ignored = run(path, "ls-files", "-z", "--others", "--ignored", "--exclude-standard",
                  "--directory", *scope)
    for name in ignored.split("\0"):
        if (not name or in_children(name) or out_of_code_scope(name)
                or (name.endswith("/") and is_worktree(path / name))):
            continue
        pairs.setdefault(name, "Git 忽略")
    build = run(path, "ls-files", "-z", "--others", "--exclude-standard", "--directory", *scope)
    for name in build.split("\0"):
        if not name or name in pairs or in_children(name) or out_of_code_scope(name):
            continue
        if OUTPUT.intersection(name.lower().split("/")[:-1]):
            pairs[name] = "构建产物或压缩包"
    if tracked is not None:
        # code 根仓 scope 不进入新顶层目录，单独列出顶层构建目录供预览核对。
        try:
            for child in path.iterdir():
                name = child.name + "/"
                if (child.name not in tracked and child.is_dir()
                        and child.name.lower() in OUTPUT and name not in pairs
                        and not in_children(name) and not linked(child)
                        and not is_worktree(child)):
                    pairs[name] = "构建产物或压缩包"
        except OSError:
            pass
    return sorted(pairs.items())


def snapshot(repo, children, key, index, upstream, ahead, *, pending_url=""):
    path = repo.path
    check_children(path, children)
    raw = run(path, "status", "--porcelain=v1", "-z", "-uno", "--no-renames",
              "--ignore-submodules=none")
    items = {line[3:]: line[:2] for line in raw.split("\0") if line}
    guard_worktrees(path, items)
    tracked = code_tracked_dirs(repo)
    skipped = []
    if tracked is not None:
        # 不遍历新项目的未跟踪内容。顶层文件和已有目录仍按原规则收集。
        skipped = [(f.path.name + "/", "新顶层目录，请用「项目建仓」独立管理")
                   for f in local_folders(repo, tracked) if not f.ignored]
        for name, xy in list(items.items()):
            top, sep, _ = name.partition("/")
            if top not in tracked and (sep or (path / name).is_dir()):
                if xy[0] != " ":
                    raise Stop(f"新顶层目录有暂存改动，请先处理 · {name}")
                del items[name]
    for n in _untracked(repo, tracked):
        items.setdefault(n, "??")
    ignored = set(run(path, "check-ignore", "--no-index", "--stdin", "-z",
                      data=paths_input(items), optional=True).split("\0")) if items else set()
    changes = []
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
    seen = {name for name, _ in skipped}
    for name, why in _omitted(repo, tracked, children):
        if name not in seen:
            skipped.append((name, why))
            seen.add(name)
    staged_tree = run(path, "write-tree")
    if not changes and repo.head:
        # 无需复制整个索引。保留暂存树和基准树的独立校验，检测扫描期间的暂存操作。
        tree = run(path, "rev-parse", "--verify", repo.head + "^{tree}")
        if tree != staged_tree or inspect(path, pending_url=pending_url) != repo:
            raise Stop("工作区或暂存区已变化，请重新扫描")
        return Plan(repo, upstream, ahead, staged_tree, tree, (), tuple(skipped))
    run(path, "read-tree", repo.head or "--empty", index=index)
    # 删除文件后可能原地建了同名目录，不能让 git add 递归收进排除项。
    deleted = [n for n, op in changes if op == "删除"]
    additions = [n for n, op in changes if op != "删除"]
    if deleted:
        run(path, "update-index", "--force-remove", "-z", "--stdin",
            data=paths_input(deleted), index=index)
    if additions:
        run(path, "add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul",
            data=paths_input(additions), index=index)
    tree = run(path, "write-tree", index=index)
    if changes:
        recorded = run(path, "diff", "--cached", "--no-renames", "--name-only", "-z", index=index)
        if set(recorded.split("\0")) - {""} - set(deleted) - set(additions):
            raise Stop("快照包含计划外的文件，请重新扫描")
    if inspect(path, pending_url=pending_url) != repo:
        raise Stop("工作区已变化，请重新扫描")
    return Plan(repo, upstream, ahead, staged_tree, tree, tuple(changes), tuple(skipped))


def preview_snapshot(repo, children, key=""):
    if inspect(repo.path) != repo:
        raise Stop("仓库已变化，请重新扫描")
    with tempfile.TemporaryDirectory() as tmp:
        return snapshot(repo, children, key, Path(tmp) / "index", "", 0)


def save_snapshot(plan, children, key, message):
    repo = plan.repo
    path = repo.path
    if inspect(path) != repo:
        raise Stop("分支、提交或远端已变化，请重新扫描")
    if not plan.changes:
        return f"无需保存 · 已排除 {len(plan.skipped)} 项"
    with tempfile.TemporaryDirectory() as tmp:
        index = Path(tmp) / "index"
        current = snapshot(repo, children, key, index, "", 0)
        if current != plan:
            raise Stop("预览后文件或暂存区变化，请重新预览")
        head = commit_snapshot(plan, index, message)
    return f"已保存快照 {head[:8]}（{len(plan.changes)} 项）· 排除 {len(plan.skipped)} 项"


def preview(repo, children, key="", *, sync=False, take_snapshot=True):
    if inspect(repo.path) != repo:
        raise Stop("仓库已变化，请重新扫描")
    upstream = fetch(repo, key, allow_new=True)
    behind = 0
    if upstream == repo.head:
        ahead = 0
    elif upstream:
        if not repo.head:
            raise Stop("远端已有提交，本地尚无提交，请先克隆或手动整合")
        ahead, behind = map(int, run(repo.path, "rev-list", "--left-right", "--count",
                                    f"{repo.head}...{upstream}").split())
        if behind and not sync:
            raise Stop("远端有未整合的提交，请先拉取或手动合并")
        if behind:
            check_children(repo.path, children, upstream)
            if ahead and not run(repo.path, "merge-base", repo.head, upstream, optional=True):
                raise Stop("两端没有共同历史，请核对远端和分支")
    else:
        ahead = int(run(repo.path, "rev-list", "--count", repo.head)) if repo.head else 0
    if not take_snapshot:
        check_children(repo.path, children)
        tracked_dirty = bool(run(repo.path, "status", "--porcelain=v1", "-z", "-uno",
                                 "--ignore-submodules=none"))
        if behind and tracked_dirty:
            raise Stop("本地有未提交的已跟踪改动，请先保存当前快照或使用「一键提交本地快照并同步」")
        dirty = tracked_dirty or bool(_untracked(repo, code_tracked_dirs(repo)))
        staged_tree = run(repo.path, "write-tree")
        tree = run(repo.path, "rev-parse", "--verify", repo.head + "^{tree}") if repo.head else staged_tree
        return Plan(repo, upstream, ahead, staged_tree, tree, (), (), behind=behind, dirty=dirty)
    with tempfile.TemporaryDirectory() as tmp:
        plan = snapshot(repo, children, key, Path(tmp) / "index", upstream, ahead)
        return replace(plan, behind=behind)


def commit_snapshot(plan, index, message):
    path = plan.repo.path
    if not message.strip():
        raise Stop("请填写提交说明")
    if run(path, "write-tree") != plan.staged or inspect(path) != plan.repo:
        raise Stop("提交前仓库或暂存区变化，已暂停")
    run(path, "commit", "-m", message, index=index)
    head = run(path, "rev-parse", "HEAD")
    if (run(path, "rev-parse", "HEAD^{tree}") != plan.tree or
            run(path, "write-tree") != plan.staged or inspect(path) != replace(plan.repo, head=head)):
        raise Stop(f"本地已提交 {head[:8]}，钩子或暂存区变化，请手动核对")
    # 仅同步索引，不检出文件。快照过程中产生的新编辑保留在工作区。
    run(path, "read-tree", head)
    return head


def large_file_details(report):
    return "\n".join([str(report.repo_path), *(
        f"提交 {item.commit} · {item.path!r} · {item.size_text}" for item in report.items)])


def publish(plan, children, key, message, *, sync=False, take_snapshot=True):
    repo = plan.repo
    path = repo.path
    if inspect(path) != repo:
        raise Stop("分支、提交或远端已变化，请重新扫描")
    if plan.behind and not sync:
        raise Stop("有待合并的远端提交，请先同步")
    if not plan.changes and not plan.ahead and not plan.behind:
        if sync:
            return "已是最新" if repo.head else "空仓库，无需同步"
        return f"无需推送 · 已排除 {len(plan.skipped)} 项"
    if fetch(repo, key, allow_new=True) != plan.upstream:
        raise Stop("远端已更新，请重新预览")
    head = repo.head
    if take_snapshot:
        with tempfile.TemporaryDirectory() as tmp:
            index = Path(tmp) / "index"
            current = snapshot(repo, children, key, index, plan.upstream, plan.ahead)
            if current != replace(plan, behind=0):
                raise Stop("预览后文件或暂存区变化，请重新预览")
            if plan.changes:
                head = commit_snapshot(plan, index, message)
    else:
        if run(path, "write-tree") != plan.staged:
            raise Stop("预览后暂存区变化，请重新预览")
    notes = []
    if sync and plan.changes:
        notes.append(f"本地快照 {head[:8]}")
    if plan.behind:
        try:
            result, head = integrate(replace(repo, head=head), plan.upstream, children)
            notes.append(result)
        except (Stop, OSError) as exc:
            error = type(exc) if isinstance(exc, (MergeConflict, MergePending)) else Stop
            raise error(" · ".join([*notes, str(exc)])) from exc
    if inspect(path) != replace(repo, head=head):
        raise Stop("推送前仓库已变化，保留本地提交")
    try:
        ref = "refs/heads/" + repo.target
        if head != plan.upstream:
            from large_files import check_committed_large_files
            report = check_committed_large_files(replace(repo, head=head), plan.upstream)
            if report.has_issues:
                raise Stop(f"推送前复核发现超过 10 MiB 的文件，未推送\n{large_file_details(report)}\n{report.advice}")
            run(path, "push", "--no-follow-tags", "--recurse-submodules=no",
                repo.remote, f"{head}:{ref}", key=key)
        tip = run(path, "ls-remote", "--refs", repo.remote, ref, key=key).split()
        if not tip or tip[0] != head:
            raise Stop("远端提交校验未通过")
        if inspect(path) != replace(repo, head=head):
            raise Stop("核验期间本地仓库已变化，请重新扫描")
    except Stop as e:
        raise Stop(" · ".join([*notes, f"本地提交 {head[:8]} 已保留", str(e)])) from e
    action = "已同步并核对" if sync else "已推送并核对"
    tail = f"排除 {len(plan.skipped)} 项" if take_snapshot else ("保留未提交改动" if plan.dirty else "")
    return " · ".join(part for part in [*notes, f"{action} {head[:8]}", tail] if part)
