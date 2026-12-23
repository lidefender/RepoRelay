"""用当前系统的 GitHub CLI 身份建私有仓库和查询可用远端。"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import manifest
from relay import Stop, resource_path

GH_INSTALL_URL = "https://cli.github.com/"
DEVICE_URL = "https://github.com/login/device"
_DEVICE_CODE_RE = re.compile(r"\b([A-Z0-9]{4}-[A-Z0-9]{4})\b")
_STATUS_LOGIN_RE = re.compile(r"Logged in to github\.com (?:account|as) ([A-Za-z0-9][A-Za-z0-9-]{0,38})\b", re.I)


def gh_executable():
    found = shutil.which("gh")
    if found:
        return found
    candidates = []
    if os.name == "nt":
        for base in (os.environ.get("PROGRAMFILES", ""), os.environ.get("LOCALAPPDATA", "")):
            if base:
                candidates.append(Path(base) / "GitHub CLI" / "gh.exe")
                candidates.append(Path(base) / "Programs" / "GitHub CLI" / "gh.exe")
    else:
        candidates.extend([Path("/opt/homebrew/bin/gh"), Path("/usr/local/bin/gh")])
    for path in candidates:
        if path.is_file():
            return str(path)
    return ""


def _clean_gh_env(*, prompt_disabled=True):
    env = dict(os.environ, GH_HOST="github.com", GH_NO_UPDATE_NOTIFIER="1", LC_ALL="C")
    for var in ("GH_TOKEN", "GITHUB_TOKEN", "GH_DEBUG"):
        env.pop(var, None)
    if prompt_disabled:
        env["GH_PROMPT_DISABLED"] = "1"
    else:
        env.pop("GH_PROMPT_DISABLED", None)
    return env


def token_for(login):
    exe = gh_executable() or "gh"
    env = _clean_gh_env(prompt_disabled=True)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        auth = subprocess.run(
            [exe, "auth", "token", "--hostname", "github.com", "--user", login],
            input=b"", capture_output=True, timeout=20, env=env, creationflags=flags,
        )
    except FileNotFoundError:
        raise Stop("请安装 GitHub CLI 并登录对应账号，或改用 SSH 密钥")
    except subprocess.TimeoutExpired:
        raise Stop(f"获取 {login} 的 gh 登录凭证超时，请稍后重试")
    token = auth.stdout.decode(errors="replace").strip() if auth.stdout else ""
    if auth.returncode or not token:
        raise Stop(f"请先通过 gh auth login 登录 {login}，并确认 gh 支持按账号选择")
    return token


def profile():
    return json.loads(resource_path("lidefender-code.json").read_text(encoding="utf-8"))


def gh(*args, login=""):
    exe = gh_executable() or "gh"
    env = dict(os.environ, GH_HOST="github.com", GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        if login:
            for var in ("GH_TOKEN", "GITHUB_TOKEN", "GH_DEBUG"):
                env.pop(var, None)
            env["GH_TOKEN"] = token_for(login)
        result = subprocess.run([exe, *args], input=b"", capture_output=True, timeout=90,
            env=env, creationflags=flags)
    except FileNotFoundError:
        raise Stop("请安装 GitHub CLI 并运行 gh auth login，也可填写已有远端地址")
    except subprocess.TimeoutExpired:
        raise Stop("GitHub 操作超时，请先核实远端是否已创建")
    if result.returncode:
        raise Stop(f"GitHub 操作失败，请检查 {login or '当前账号'} 的 gh 登录、权限和仓库名")
    return result.stdout.decode().strip()


def gh_logged_in_accounts():
    """查询本机 gh 已在 github.com 登录且状态正常的账号列表（小写）。"""
    exe = gh_executable() or "gh"
    env = _clean_gh_env(prompt_disabled=True)
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = subprocess.run(
            [exe, "auth", "status", "--hostname", "github.com", "--json", "hosts"],
            input=b"", capture_output=True, timeout=20, env=env, creationflags=flags,
        )
    except FileNotFoundError:
        raise Stop("未检测到 GitHub CLI (gh)，请先点击「一键安装 gh」或手动安装")
    except subprocess.TimeoutExpired:
        raise Stop("检测 gh 登录状态超时，请稍后重试")

    logins = []
    if res.returncode == 0 and res.stdout:
        try:
            payload = json.loads(res.stdout.decode(errors="replace"))
            items = (payload.get("hosts") or {}).get("github.com") or []
            for item in items:
                if item.get("state") == "success" and item.get("login"):
                    name = str(item["login"]).strip().casefold()
                    if name and name not in logins:
                        logins.append(name)
            return logins
        except ValueError:
            pass

    # 兼容旧版 gh（不支持 --json hosts）或部分账号失效返回非零的情况
    try:
        text_res = subprocess.run(
            [exe, "auth", "status", "--hostname", "github.com"],
            input=b"", capture_output=True, timeout=20, env=env, creationflags=flags,
        )
    except FileNotFoundError:
        raise Stop("未检测到 GitHub CLI (gh)，请先点击「一键安装 gh」或手动安装")
    except subprocess.TimeoutExpired:
        raise Stop("检测 gh 登录状态超时，请稍后重试")
    combined = (text_res.stdout + b"\n" + text_res.stderr).decode(errors="replace")
    for match in _STATUS_LOGIN_RE.finditer(combined):
        name = match.group(1).strip().casefold()
        if name and name not in logins:
            logins.append(name)
    return logins


def gh_web_login(on_code=None, on_proc=None, cancel_check=None):
    """通过 gh 设备码网页流登录 GitHub，返回认证后的登录名（小写）。"""
    exe = gh_executable() or "gh"
    try:
        before = set(gh_logged_in_accounts())
    except Stop:
        before = set()

    env = _clean_gh_env(prompt_disabled=False)
    env["GH_BROWSER"] = "cmd /c exit 0" if os.name == "nt" else "true"
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(
            [exe, "auth", "login", "--hostname", "github.com", "--git-protocol", "https", "--web"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=flags,
        )
    except FileNotFoundError:
        raise Stop("未检测到 GitHub CLI (gh)，请先点击「一键安装 gh」或手动安装")

    if on_proc:
        on_proc(proc)

    sent_enter = False
    code_emitted = False
    captured = []
    try:
        assert proc.stdout is not None
        buf = ""
        while True:
            chunk = proc.stdout.read(1)
            if not chunk:
                break
            ch = chunk.decode(errors="replace")
            buf += ch
            captured.append(ch)
            if not code_emitted:
                m = _DEVICE_CODE_RE.search(buf)
                if m:
                    code_emitted = True
                    if on_code:
                        on_code(m.group(1), DEVICE_URL)
                    if not sent_enter and proc.stdin:
                        sent_enter = True
                        try:
                            proc.stdin.write(b"\n")
                            proc.stdin.flush()
                            proc.stdin.close()
                        except OSError:
                            pass
            elif not sent_enter and "press enter" in buf.lower() and proc.stdin:
                sent_enter = True
                try:
                    proc.stdin.write(b"\n")
                    proc.stdin.flush()
                    proc.stdin.close()
                except OSError:
                    pass
            if len(buf) > 4096:
                buf = buf[-1024:]
        rc = proc.wait()
    finally:
        if on_proc:
            on_proc(None)

    if cancel_check and cancel_check():
        raise Stop("已取消 gh 登录")
    if rc:
        detail = "".join(captured).strip()
        tail = detail.splitlines()[-1] if detail else ""
        raise Stop(f"gh 网页登录未完成{(' · ' + tail[:200]) if tail else ''}")

    after = gh_logged_in_accounts()
    added = [name for name in after if name not in before]
    if added:
        return added[-1]
    # 复登已有账号时，查询当前激活账号
    try:
        res = subprocess.run(
            [exe, "api", "user", "--jq", ".login"],
            input=b"", capture_output=True, timeout=20, env=_clean_gh_env(prompt_disabled=True),
            creationflags=flags,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.decode(errors="replace").strip().casefold()
    except (FileNotFoundError, subprocess.TimeoutExpired):
        pass
    if after:
        return after[0]
    raise Stop("gh 登录已结束，但未能识别到已登录的 GitHub 账号")


def install_gh():
    """按平台调用系统包管理器安装 GitHub CLI (gh)。"""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if os.name == "nt":
        winget = shutil.which("winget")
        if not winget:
            raise Stop(f"未找到 winget，请前往 {GH_INSTALL_URL} 下载安装 GitHub CLI")
        cmd = [
            winget, "install", "--id", "GitHub.cli", "-e", "--source", "winget",
            "--accept-package-agreements", "--accept-source-agreements",
        ]
    elif sys.platform == "darwin":
        brew = shutil.which("brew")
        if not brew:
            for candidate in ("/opt/homebrew/bin/brew", "/usr/local/bin/brew"):
                if Path(candidate).is_file():
                    brew = candidate
                    break
        if not brew:
            raise Stop(f"未找到 Homebrew，请前往 {GH_INSTALL_URL} 下载安装 GitHub CLI")
        cmd = [brew, "install", "gh"]
    else:
        raise Stop(f"当前系统请参考 {GH_INSTALL_URL} 安装 GitHub CLI")

    try:
        res = subprocess.run(cmd, input=b"", capture_output=True, timeout=300, creationflags=flags)
    except subprocess.TimeoutExpired:
        raise Stop(f"安装 GitHub CLI 超时，请稍后重试或前往 {GH_INSTALL_URL} 手动安装")
    except FileNotFoundError:
        raise Stop(f"无法启动包管理器，请前往 {GH_INSTALL_URL} 手动安装 GitHub CLI")

    exe = gh_executable()
    if res.returncode and not exe:
        err = (res.stderr or res.stdout).decode(errors="replace").strip()
        raise Stop(f"安装 GitHub CLI 失败：{err[:240] or res.returncode}。也可前往 {GH_INSTALL_URL} 手动安装")
    if not exe:
        raise Stop("安装已完成但尚未在 PATH 中找到 gh，请重启 RepoRelay 后重试")
    return exe


def private_url(name):
    pattern = r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]{1,100}"
    if (not re.fullmatch(pattern, name) or name.lower().endswith(".git")
            or name.split("/")[-1] in {".", ".."}):
        raise Stop("请按 所有者/仓库名 填写，例如 lidefender/MyProject")
    return f"git@github.com:{name}.git"


def create_repo(name, login="", *, public=False):
    url = private_url(name)
    expected = name.split("/")[0].casefold()
    label = "公开" if public else "私有"
    if login and login.casefold() != expected:
        raise Stop(f"{label}仓库所有者与所选账号不符")
    if gh("api", "user", "--jq", ".login", login=login).casefold() != expected:
        raise Stop("请使用 gh auth login 登录所填写的个人账号")
    gh("repo", "create", name, "--public" if public else "--private", login=login)
    data = json.loads(gh("repo", "view", name, "--json", "nameWithOwner,isPrivate,sshUrl", login=login))
    if (data.get("isPrivate") is not (not public) or data["nameWithOwner"].casefold() != name.casefold()
            or data["sshUrl"].casefold() != url.casefold()):
        raise Stop(f"创建后未能核实{label}属性或仓库地址，已停止推送")


def create_private(name, login=""):
    create_repo(name, login, public=False)


def list_projects(login=""):
    owner = login or "lidefender"
    if login and gh("api", "user", "--jq", ".login", login=login).casefold() != login.casefold():
        raise Stop(f"GitHub CLI 返回的账号与 {login} 不符")
    rows = json.loads(gh("repo", "list", owner, "--limit", "1000",
                        "--json", "nameWithOwner,defaultBranchRef,isEmpty,isArchived", login=login))
    choices = {}
    for row in rows:
        name = row["nameWithOwner"]
        branch = (row.get("defaultBranchRef") or {}).get("name")
        if (name.lower().startswith(owner.casefold() + "/") and name.lower() != "lidefender/code"
                and branch and not row["isEmpty"] and not row["isArchived"]):
            try:
                choices[name if login else name.split("/", 1)[1]] = (private_url(name), branch)
            except Stop:
                continue
    return choices


def matched(choices, selected):
    config = profile()
    entries = [config["root"]]
    used = set()
    for child in config["children"]:
        name = selected.get(child["path"])
        if not name:
            continue
        if name not in choices or name in used:
            raise Stop("请选择有效且不重复的子仓库")
        used.add(name)
        url, branch = choices[name]
        entries.append(dict(child, url=url, branch=branch))
    return manifest.validate(entries)
