"""GitHub 密钥配置。只有经验证的公钥可交给界面。"""
import os
import re
import subprocess
from pathlib import Path

from relay import Stop, github_ssh, linked

ADD_KEY_URL = "https://github.com/settings/ssh/new"


def username(text):
    name = text.strip().lower()
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?", name) or "--" in name:
        raise Stop("请填写 GitHub 用户名，例如 lidefender，不要填写邮箱或网址")
    return name


def invoke(args):
    try:
        return subprocess.run(args, input=b"", capture_output=True, timeout=20,
            env=dict(os.environ, LC_ALL="C", SSH_ASKPASS_REQUIRE="never"),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError:
        raise Stop(f"找不到 {args[0]}，请安装 OpenSSH 客户端并检查 PATH")
    except subprocess.TimeoutExpired:
        raise Stop(f"{args[0]} 超时，请检查网络或本机 OpenSSH 后重试")


def key_path(login):
    return Path.home().resolve() / ".ssh" / ("reporelay-" + login) / "id_ed25519"


def generate(login):
    login = username(login)
    private = key_path(login)
    folder = private.parent
    ssh = folder.parent
    public = private.with_suffix(".pub")
    if any(linked(p) for p in (ssh, folder, private, public)):
        raise Stop("密钥目录或文件包含链接，请检查 ~/.ssh")
    if any((p / ".git").exists() for p in (folder, *folder.parents)):
        raise Stop("密钥目录位于 Git 工作区，请从管理账号导入工作区外的密钥")
    ssh.mkdir(mode=0o700, exist_ok=True)
    if os.name != "nt":
        for directory in (ssh, folder):
            if directory.exists() and (directory.stat().st_uid != os.getuid()
                                       or directory.stat().st_mode & 0o022):
                raise Stop(f"目录所有者或写权限不安全，请检查 {directory}")
    # 只有本次独占创建目录成功时才生成新文件。中断后绝不覆盖残留文件。
    if not folder.exists():
        folder.mkdir(mode=0o700)
        try:
            result = invoke(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C",
                             "RepoRelay-" + login, "-f", str(private)])
            if result.returncode:
                raise Stop(f"密钥生成失败，请检查 OpenSSH 及目录权限 · {folder}")
        except (Stop, OSError):
            # 仅清理由本次操作创建且仍为空的目录，方便补装 OpenSSH 后重试。
            try:
                folder.rmdir()
            except OSError:
                pass
            raise
    if not private.is_file() or not public.is_file():
        raise Stop(f"密钥文件不完整，未覆盖任何文件。请检查 {folder}")
    if os.name != "nt" and (private.stat().st_uid != os.getuid() or private.stat().st_mode & 0o077):
        raise Stop("私钥权限不安全，仅允许本机用户访问")
    derived = invoke(["ssh-keygen", "-y", "-P", "", "-f", str(private)])
    parts = derived.stdout.split()[:2]
    with public.open("rb") as stream:
        stored = stream.read(4096).split()[:2]
    if (derived.returncode or len(parts) != 2 or parts[0] != b"ssh-ed25519"
            or not re.fullmatch(rb"[A-Za-z0-9+/]{68}", parts[1]) or stored != parts):
        raise Stop("公私钥不匹配或无法读取，未复制。已有加密私钥请从管理账号导入")
    return private, b" ".join(parts).decode("ascii") + " RepoRelay-" + login


def verify(login, private):
    login = username(login)
    if not private.is_file() or linked(private) or private.suffix.lower() == ".pub":
        raise Stop("私钥不可用，请核对路径")
    result = invoke([*github_ssh(private), "-T", "git@github.com"])
    output = (result.stderr + b"\n" + result.stdout).decode(errors="replace")
    match = re.search(r"^Hi ([A-Za-z0-9-]+)! You've successfully authenticated,"
                      r" but GitHub does not provide shell access\.\r?$", output, re.M)
    if match and result.returncode == 1:
        if match[1].lower() != login:
            raise Stop(f"密钥实际属于 {match[1]}，与 {login} 不符。请检查浏览器登录的账号，未保存绑定")
        return login
    if "host key verification failed" in output.lower() or "host identification" in output.lower():
        raise Stop("GitHub 主机密钥校验失败，请核对 GitHub 官方指纹，勿跳过校验")
    if "permission denied" in output.lower():
        raise Stop("GitHub 未接受密钥。请确认已保存认证公钥，带口令私钥需先加入 ssh-agent")
    if result.returncode == 255:
        raise Stop("SSH 连接失败，请检查 github.com 的 22 端口、网络和私钥权限")
    raise Stop("未收到 GitHub 的账号认证成功信息，请检查配置后重试")
