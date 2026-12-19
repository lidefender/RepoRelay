"""跨平台 DSH 配置分包与安全同步核心（纯标准库，参考 dsh-config-pack）。

设计要点：
- 非密钥配置、技能目录与 link: 本地插件源码展开写入 sync_dir（默认 <工作区>/dsh-config/），
  便于 Git diff 与 RepoRelay 跨设备一键同步；
- 带密钥文件单独打包为 dsh-secrets-<时间戳>.zip，并幂等维护 sync_dir/.gitignore 阻止上传；
- 导入时默认保留目标机已有密钥文件（overwrite_secrets=False），覆盖前自动备份。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from relay import Stop, linked

PACKER_ID = "reporelay-dsh-pack"
FORMAT_VERSION = 1
SECRETS_PREFIX = "dsh-secrets-"
PLUGINS_RESTORE_DIR = "dsh-config-pack-plugins"
PENDING_INSTALL_FILE = "dsh-config-pack-pending-install.json"
MODEL_ROWS_TO_DROP = ("llm-pi-ai", "agent-default-model", "subagent-model-selection-settings")
SKILL_DIRS = (
    ("skills", "dsh/skills"),
    ("skill-groups", "dsh/skill-groups"),
)
PLUGIN_EXCLUDE_DIRS = frozenset({"node_modules", ".git", ".scratch", "releases"})
CONFIG_EXTS = frozenset({
    ".json", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env", ".properties",
})
EXEMPT_FILENAMES = frozenset({
    "package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml", "cordis.patch.yml", "skill.md",
})
SECRET_EXACT_NAMES = frozenset({
    ".credentials.yaml", ".credentials.yml", ".env",
    "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
    ".npmrc", ".netrc", ".git-credentials",
})
SECRET_EXTS = frozenset({".env", ".pem", ".key", ".p12", ".pfx", ".ppk"})
SECRET_KEYWORDS = ("secret", "token", "api_key", "apikey")

GITIGNORE_BEGIN = "# RepoRelay DSH 密钥保护（自动维护）"
GITIGNORE_LINES = (
    GITIGNORE_BEGIN,
    "dsh-secrets*.zip",
    ".credentials.yaml",
    ".credentials.yml",
    ".credentials*",
    "secrets/",
    "*.env",
    ".env.*",
    "*.pem",
    "*.key",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "# RepoRelay DSH 密钥保护结束",
)

_ROW_START_RE = re.compile(r"^-[ \t]+id:[ \t]*['\"]?([^'\"\r\n]+?)['\"]?[ \t]*$")
_DSH_ABS_PREFIX_RE = re.compile(
    r"(?<![:\w\\/])(?:[A-Za-z]:[\\/]|/)[^\s\"',;\r\n]*?[\\/]\.dsh[\\/]"
)
_API_KEY_YAML_RE = re.compile(
    r"""^\s*(?:['"]?api[-_]?key['"]?\s*:\s*)(.+?)\s*$""",
    re.IGNORECASE,
)
_API_KEY_JSON_RE = re.compile(
    r"""["']api[-_]?key["']\s*:\s*["']([^"']+)["']""",
    re.IGNORECASE,
)
_ENV_REF_RE = re.compile(
    r"""^(?:\$\{[^}]+\}|\$[A-Za-z_][A-Za-z0-9_]*|env:\S+|<\s*[^>]+>|""|''|null|~|none)$""",
    re.IGNORECASE,
)
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]|^[A-Za-z]:")


@dataclass(frozen=True)
class ExportResult:
    sync_dir: Path
    file_count: int
    plugin_names: tuple[str, ...]
    secrets_zip: Path | None
    secret_count: int
    gitignore_updated: bool
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class ImportResult:
    dsh_home: Path
    backup_dir: Path | None
    restored_count: int
    restored_secrets: tuple[str, ...] = ()
    kept_secrets: tuple[str, ...] = ()
    plugins_queued: tuple[str, ...] = ()
    pending_install_file: Path | None = None
    warnings: tuple[str, ...] = ()


def resolve_dsh_home() -> Path:
    return Path.home() / ".dsh"


def _local_stamp() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S")


def _unique_path(parent: Path, name: str) -> Path:
    p = Path(name)
    stem, suffix = p.stem, p.suffix
    candidate = parent / name
    idx = 2
    while candidate.exists():
        candidate = parent / f"{stem}-{idx}{suffix}"
        idx += 1
    return candidate


def _chmod_if_posix(path: Path, mode: int):
    if os.name != "nt":
        try:
            os.chmod(path, mode)
        except OSError:
            pass


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _sanitize_text(value: str) -> str:
    text = str(value or "")
    text = re.sub(r"\\\\[^\r\n\"'<>]+", "<path>", text)
    text = re.sub(r"[A-Za-z]:[\\/][^\r\n\"'<>]*", "<path>", text)
    text = re.sub(r"(^|[\s(])/[^\s\"'<>)]+", r"\1<path>", text)
    return text


def is_secret_filename(filename: str) -> bool:
    low = filename.lower()
    if low.endswith(".pub"):
        return False
    if low.endswith(".bak") or ".bak." in low or ".bak-" in low:
        return False
    if any(tok in low for tok in (".example", ".sample", ".template")):
        return False
    if low in SECRET_EXACT_NAMES:
        return True
    if low.startswith(".credentials") and (low.endswith(".yaml") or low.endswith(".yml")):
        return True
    if low.startswith(".env."):
        return True
    ext = Path(low).suffix
    if ext in SECRET_EXTS:
        return True
    if low in EXEMPT_FILENAMES:
        return False
    if ext in CONFIG_EXTS and any(k in low for k in SECRET_KEYWORDS):
        return True
    return False


def _plugin_excluded(name: str) -> bool:
    low = name.lower()
    return (
        name in PLUGIN_EXCLUDE_DIRS
        or low.startswith(".pack-staging")
        or low.endswith(".zip")
        or low.endswith(".bak")
    )


def _dep_key_to_name(key: str) -> str:
    i = key.find("/")
    raw = key[i + 1:] if i > 0 else key
    safe = re.sub(r"[\\/]+", "_", raw).strip()
    return "_" if (not safe or safe in (".", "..")) else safe


def _read_package_name(plugin_dir: Path) -> str | None:
    pkg_file = plugin_dir / "package.json"
    if not pkg_file.is_file() or linked(pkg_file):
        return None
    try:
        data = json.loads(pkg_file.read_text(encoding="utf-8"))
        name = data.get("name")
        return name if isinstance(name, str) and name.strip() else None
    except (OSError, ValueError):
        return None


def _split_top_level_blocks(text: str) -> list[tuple[str | None, str]]:
    """按列 0 的 '- ' 行切分 Cordis YAML 顶层块（不做 YAML 反序列化，保留原字节）。"""
    lines = text.splitlines(keepends=True)
    starts = [i for i, ln in enumerate(lines) if re.match(r"^-(?:[ \t]|$)", ln)]
    if not starts:
        return [(None, text)]
    blocks: list[tuple[str | None, str]] = []
    if starts[0] > 0:
        blocks.append((None, "".join(lines[:starts[0]])))
    for n, start in enumerate(starts):
        end = starts[n + 1] if n + 1 < len(starts) else len(lines)
        while end > start + 1 and (lines[end - 1].strip() == "" or lines[end - 1].startswith("#")):
            end -= 1
        head_match = _ROW_START_RE.match(lines[start].rstrip("\r\n"))
        block_id = head_match.group(1).strip() if head_match else None
        blocks.append((block_id, "".join(lines[start:end])))
        next_start = starts[n + 1] if n + 1 < len(starts) else len(lines)
        if end < next_start:
            blocks.append((None, "".join(lines[end:next_start])))
    return blocks


def strip_top_level_rows(text: str, ids=MODEL_ROWS_TO_DROP) -> tuple[str, list[str]]:
    wanted = set(ids)
    kept, removed = [], []
    for block_id, chunk in _split_top_level_blocks(text):
        if block_id is not None and block_id in wanted:
            removed.append(block_id)
        else:
            kept.append(chunk)
    return "".join(kept), removed


def extract_top_level_rows(text: str, ids=MODEL_ROWS_TO_DROP) -> list[str]:
    wanted = set(ids)
    return [chunk for block_id, chunk in _split_top_level_blocks(text) if block_id in wanted]


def merge_kept_model_rows(incoming_text: str, existing_target_text: str) -> str:
    """用目标机现有的模型配置行替换传入配置里的模型行，保留新非模型配置。"""
    stripped, _ = strip_top_level_rows(incoming_text, MODEL_ROWS_TO_DROP)
    kept_blocks = extract_top_level_rows(existing_target_text, MODEL_ROWS_TO_DROP)
    if not kept_blocks:
        return stripped
    eol = "\r\n" if "\r\n" in stripped else "\n"
    sep = "" if (not stripped or stripped.endswith(("\n", "\r"))) else eol
    tail = eol.join(b if b.endswith(("\n", "\r")) else b + eol for b in kept_blocks)
    return stripped + sep + (eol if stripped else "") + tail


def rewrite_dsh_paths(text: str, dsh_home: Path) -> str:
    posix_home = dsh_home.as_posix().rstrip("/")
    return _DSH_ABS_PREFIX_RE.sub(lambda _m: posix_home + "/", text)


def _scan_plaintext_api_keys(rel_name: str, text: str) -> list[str]:
    warnings = []
    for idx, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = _API_KEY_YAML_RE.match(line)
        val = None
        if m:
            raw = m.group(1).split(" #", 1)[0].strip()
            val = raw.strip("'\"") if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"') else raw
        else:
            mj = _API_KEY_JSON_RE.search(line)
            if mj:
                val = mj.group(1).strip()
        if val is not None and val and not _ENV_REF_RE.match(val):
            warnings.append(f"{rel_name} 第 {idx} 行检测到疑似明文 apiKey（已保留未修改，请人工核对）")
    return warnings


def _ensure_gitignore(sync_dir: Path) -> bool:
    gi_path = sync_dir / ".gitignore"
    existing = gi_path.read_text(encoding="utf-8") if gi_path.is_file() and not linked(gi_path) else ""
    existing_lines = {ln.strip() for ln in existing.splitlines()}
    missing = [ln for ln in GITIGNORE_LINES if ln.strip() not in existing_lines]
    if not missing:
        return False
    block = "\n".join(GITIGNORE_LINES) + "\n"
    if GITIGNORE_BEGIN in existing:
        # 仅补齐缺失规则行，不重复整块
        eol = "\r\n" if "\r\n" in existing else "\n"
        sep = "" if (not existing or existing.endswith(("\n", "\r"))) else eol
        new_text = existing + sep + eol.join(missing) + eol
    else:
        eol = "\r\n" if "\r\n" in existing else "\n"
        sep = "" if not existing else (eol if existing.endswith(("\n", "\r")) else eol + eol)
        new_text = existing + sep + block.replace("\n", eol)
    gi_path.write_text(new_text, encoding="utf-8")
    return True


def _validate_safe_rel(rel: str) -> str:
    if not rel or "\x00" in rel:
        raise Stop("检测到非法空路径或空字节")
    norm = rel.replace("\\", "/")
    if norm.startswith("/") or _WIN_DRIVE_RE.match(norm):
        raise Stop(f"检测到非法绝对路径或盘符：{rel}")
    parts = [p for p in norm.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise Stop(f"检测到越界路径段：{rel}")
    return "/".join(parts)


def _check_no_internal_links(base: Path, rel: str):
    cur = base
    for part in rel.split("/"):
        cur = cur / part
        if cur.exists() and linked(cur):
            raise Stop(f"路径包含符号链接或重解析点，已拒绝：{rel}")


def _check_disjoint(dsh_home: Path, sync_dir: Path):
    dh = dsh_home.resolve()
    sd = sync_dir.resolve()
    if dh == sd or sd.is_relative_to(dh) or dh.is_relative_to(sd):
        raise Stop("同步目录与 DSH 目录不能相同或相互包含")


def _walk_dir_split(root: Path, rel_prefix: str, *, filter_plugins: bool = False):
    """遍历目录并按常规/密钥文件分流，跳过符号链接。"""
    normal: list[tuple[Path, str]] = []
    secrets: list[tuple[Path, str]] = []
    for base, dirs, files in os.walk(root):
        base_path = Path(base)
        dirs[:] = sorted(
            d for d in dirs
            if not linked(base_path / d) and (not filter_plugins or not _plugin_excluded(d))
        )
        for fname in sorted(files):
            if filter_plugins and _plugin_excluded(fname):
                continue
            full = base_path / fname
            if linked(full) or not full.is_file():
                continue
            sub = full.relative_to(root).as_posix()
            rel = f"{rel_prefix}/{sub}"
            if is_secret_filename(fname):
                secrets.append((full, rel))
            else:
                normal.append((full, rel))
    return normal, secrets


def _allowed_secret_target(dsh_home: Path, arcname: str) -> tuple[str, Path]:
    """校验密钥 zip 条目允许前缀，并映射为目标机安全绝对路径。"""
    clean = _validate_safe_rel(arcname)
    parts = clean.split("/")
    if parts[0] == "dsh":
        if len(parts) == 2 and is_secret_filename(parts[1]):
            return "secret", dsh_home / parts[1]
        if len(parts) >= 3 and parts[1] in ("skills", "skill-groups"):
            return "skill", dsh_home.joinpath(*parts[1:])
    elif parts[0] == "plugins" and len(parts) >= 3:
        return "plugin", dsh_home / PLUGINS_RESTORE_DIR / Path(*parts[1:])
    raise Stop(f"密钥压缩包包含未授权路径：{arcname}")


def _scan_secrets_zip(zip_path: Path) -> list[tuple[zipfile.ZipInfo, str]]:
    if not zip_path.is_file() or linked(zip_path) or zip_path.suffix.lower() != ".zip":
        raise Stop(f"密钥压缩包不可用：{zip_path.name}")
    items: list[tuple[zipfile.ZipInfo, str]] = []
    seen_lower: set[str] = set()
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                mode = (info.external_attr >> 16) & 0o170000
                if mode == stat.S_IFLNK or (mode != 0 and mode != stat.S_IFREG):
                    raise Stop(f"密钥压缩包包含符号链接或特殊文件：{info.filename}")
                clean = _validate_safe_rel(info.filename)
                low = clean.casefold()
                if low in seen_lower:
                    raise Stop(f"密钥压缩包存在重复路径：{clean}")
                seen_lower.add(low)
                items.append((info, clean))
    except zipfile.BadZipFile as exc:
        raise Stop(f"密钥压缩包已损坏：{exc}") from exc
    return items


def find_latest_secrets_zip(sync_dir: Path) -> Path | None:
    if not sync_dir.is_dir():
        return None
    candidates = [
        p for p in sync_dir.iterdir()
        if p.is_file() and not linked(p)
        and p.name.lower().startswith(SECRETS_PREFIX)
        and p.suffix.lower() == ".zip"
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda p: (p.stat().st_mtime_ns, p.name))


def _build_restore_doc(manifest: dict, has_secrets_zip: bool) -> str:
    lines = [
        "# DSH 配置恢复说明",
        "",
        f"- 打包工具：`{manifest['packer']}`（格式 v{manifest['formatVersion']}）",
        f"- 生成时间：{manifest['generatedAt']}",
        f"- 密钥压缩包：{'已单独生成（已加入 .gitignore，严禁上传 Git）' if has_secrets_zip else '未生成'}",
        f"- 非密钥文件数：{len(manifest['files'])}",
        f"- 插件源码：{', '.join(p['name'] for p in manifest['plugins']) or '无'}",
        "",
        "## 恢复步骤",
        "",
        "1. 在目标机打开 RepoRelay → **工具 → DSH 配置打包与同步…**，选择本目录并点击导入。",
        "2. 导入时默认**保留本机已有密钥文件**（例如插件升级不会覆盖 `.credentials.yaml`）。",
        "3. 如需从密钥压缩包补回或覆盖密钥，请单独通过安全方式传递 `dsh-secrets-*.zip` 并在导入时按需勾选。",
        "4. 导入完成后重启 DSH 客户端以自动安装待安装插件队列。",
        "",
    ]
    if manifest.get("registryDepsNotPacked"):
        lines.append("## 未打包的注册表依赖（需另行安装）")
        lines.append("")
        lines.extend(f"- `{dep}`" for dep in manifest["registryDepsNotPacked"])
        lines.append("")
    if manifest.get("warnings"):
        lines.append("## 注意与告警")
        lines.append("")
        lines.extend(f"- {w}" for w in manifest["warnings"])
        lines.append("")
    return "\n".join(lines)


def _clear_managed_sync_entries(sync_dir: Path, old_manifest: dict | None):
    for managed in ("dsh", "plugins"):
        target = sync_dir / managed
        if target.exists() and linked(target):
            raise Stop(f"同步目录中的 {managed} 是符号链接，已拒绝清理")
    if old_manifest:
        for item in old_manifest.get("files", []):
            rel = item.get("path", "")
            if not isinstance(rel, str):
                continue
            try:
                clean = _validate_safe_rel(rel)
            except Stop:
                continue
            if clean.startswith(".git/") or clean == ".gitignore":
                continue
            fp = sync_dir / Path(*clean.split("/"))
            if fp.is_file() and not linked(fp):
                fp.unlink()
    for managed in ("dsh", "plugins"):
        target = sync_dir / managed
        if target.is_dir() and not linked(target):
            shutil.rmtree(target)
    for fn in ("manifest.json", "恢复说明.md"):
        fp = sync_dir / fn
        if fp.is_file() and not linked(fp):
            fp.unlink()


def export_dsh_config(
    dsh_home: Path,
    sync_dir: Path,
    *,
    include_models: bool = True,
    include_skills: bool = True,
    include_plugins: bool = True,
    pack_secrets: bool = True,
) -> ExportResult:
    dsh_home = Path(dsh_home)
    sync_dir = Path(sync_dir)
    if not dsh_home.is_dir():
        raise Stop(f"未找到 DSH 目录：{dsh_home}")
    sync_dir.mkdir(parents=True, exist_ok=True)
    _check_disjoint(dsh_home, sync_dir)

    # 校验旧 manifest 归属，防止误清非受控目录
    old_manifest = None
    old_manifest_path = sync_dir / "manifest.json"
    if old_manifest_path.exists():
        if linked(old_manifest_path) or not old_manifest_path.is_file():
            raise Stop("同步目录 manifest.json 不是常规文件，已拒绝导出")
        try:
            old_manifest = json.loads(old_manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise Stop(f"无法读取已有 manifest.json，已拒绝清理：{exc}") from exc
        if old_manifest.get("packer") != PACKER_ID:
            raise Stop("目标同步目录不是由 RepoRelay 生成，已拒绝清理其中的文件")

    profile_dir = dsh_home / "profiles" / "desktop"
    patch_path = profile_dir / "cordis.patch.yml"
    pkg_path = profile_dir / "package.json"
    for req_path, label in ((patch_path, "dsh/profiles/desktop/cordis.patch.yml"),
                            (pkg_path, "dsh/profiles/desktop/package.json")):
        if not req_path.is_file() or linked(req_path):
            raise Stop(f"缺少关键文件，无法导出：{label}")

    try:
        pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Stop(f"无法解析 desktop package.json：{exc}") from exc
    deps = pkg.get("dependencies") if isinstance(pkg.get("dependencies"), dict) else {}

    warnings: list[str] = []
    secret_items: list[tuple[Path, str]] = []
    plugin_entries: list[dict] = []

    with tempfile.TemporaryDirectory(prefix="reporelay-dsh-stage-") as tmp:
        stage = Path(tmp)

        def stage_copy(src: Path, rel: str):
            dest = stage / Path(*rel.split("/"))
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)

        def stage_write_utf8(rel: str, text: str):
            dest = stage / Path(*rel.split("/"))
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text, encoding="utf-8")

        # 顶层密钥文件（.credentials* / .env 等）
        for entry in sorted(dsh_home.iterdir(), key=lambda p: p.name):
            if entry.is_file() and not linked(entry) and is_secret_filename(entry.name):
                secret_items.append((entry, f"dsh/{entry.name}"))

        # 用户级 cordis.patch.yml
        user_patch = dsh_home / "cordis.patch.yml"
        if user_patch.is_file() and not linked(user_patch):
            up_text = user_patch.read_text(encoding="utf-8")
            warnings.extend(_scan_plaintext_api_keys("dsh/cordis.patch.yml", up_text))
            stage_write_utf8("dsh/cordis.patch.yml", up_text)
        else:
            warnings.append("无用户级 cordis.patch.yml（跳过）")

        # desktop cordis.patch.yml
        dp_text = patch_path.read_text(encoding="utf-8")
        if include_models:
            stage_write_utf8("dsh/profiles/desktop/cordis.patch.yml", dp_text)
            warnings.extend(_scan_plaintext_api_keys("dsh/profiles/desktop/cordis.patch.yml", dp_text))
        else:
            stripped, removed = strip_top_level_rows(dp_text, MODEL_ROWS_TO_DROP)
            if not removed:
                warnings.append("未找到模型配置行（llm-pi-ai / agent-default-model / subagent-model-selection-settings）")
            stage_write_utf8("dsh/profiles/desktop/cordis.patch.yml", stripped)
            warnings.extend(_scan_plaintext_api_keys("dsh/profiles/desktop/cordis.patch.yml", stripped))

        for fname in ("package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml"):
            fp = profile_dir / fname
            if fp.is_file() and not linked(fp):
                stage_copy(fp, f"dsh/profiles/desktop/{fname}")
            else:
                warnings.append(f"desktop profile 缺少 {fname}（跳过）")

        # 技能目录
        skills_count = 0
        if include_skills:
            for dir_name, rel_prefix in SKILL_DIRS:
                src_dir = dsh_home / dir_name
                if not src_dir.is_dir() or linked(src_dir):
                    warnings.append(f"无 {dir_name} 目录（跳过）")
                    continue
                normal, sec = _walk_dir_split(src_dir, rel_prefix)
                secret_items.extend(sec)
                if not normal and not sec:
                    warnings.append(f"{dir_name} 目录为空（跳过）")
                    continue
                for full, rel in normal:
                    stage_copy(full, rel)
                    skills_count += 1

        # link: 本地插件源码
        if include_plugins:
            for key, value in sorted(deps.items()):
                if not isinstance(value, str) or not value.startswith("link:"):
                    continue
                pl_name = _dep_key_to_name(key)
                target = (profile_dir / value[len("link:"):]).resolve()
                pkg_name = _read_package_name(target) or key
                plugin_entries.append({"name": pl_name, "packageName": pkg_name, "source": "link: 依赖"})
                if not target.is_dir() or linked(target):
                    warnings.append(f"link 插件目录不存在或为链接，跳过：{pl_name}")
                    continue
                normal, sec = _walk_dir_split(target, f"plugins/{pl_name}", filter_plugins=True)
                secret_items.extend(sec)
                for full, rel in normal:
                    stage_copy(full, rel)

        if secret_items and not pack_secrets:
            warnings.append(f"检测到 {len(secret_items)} 个密钥文件，已按选项排除（未生成密钥压缩包）")

        # 打包密钥 zip（先在 staging 生成）
        secrets_zip_stage: Path | None = None
        secrets_zip_dest: Path | None = None
        if pack_secrets and secret_items:
            secrets_zip_dest = _unique_path(sync_dir, f"{SECRETS_PREFIX}{_local_stamp()}.zip")
            secrets_zip_stage = stage / secrets_zip_dest.name
            with zipfile.ZipFile(secrets_zip_stage, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                for full, rel in secret_items:
                    zf.write(full, arcname=rel)
            _chmod_if_posix(secrets_zip_stage, 0o600)

        # 生成 manifest.json 与 恢复说明.md
        files_meta = []
        for base, dirs, files in os.walk(stage):
            base_path = Path(base)
            dirs.sort()
            for fname in sorted(files):
                full = base_path / fname
                if secrets_zip_stage is not None and full == secrets_zip_stage:
                    continue
                rel = full.relative_to(stage).as_posix()
                files_meta.append({
                    "path": rel,
                    "bytes": full.stat().st_size,
                    "sha256": _sha256_file(full),
                })

        registry_deps = [
            f"{k}@{_sanitize_text(v)}" if isinstance(v, str) and not v.startswith(("link:", "file:")) else k
            for k, v in sorted(deps.items())
            if not isinstance(v, str) or not v.startswith("link:")
        ]
        manifest = {
            "packer": PACKER_ID,
            "formatVersion": FORMAT_VERSION,
            "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "includes": {
                "credentials": False,
                "models": bool(include_models),
                "skills": skills_count > 0,
                "plugins": bool(include_plugins),
            },
            "plugins": plugin_entries,
            "registryDepsNotPacked": registry_deps,
            "secretCount": len(secret_items),
            "files": files_meta,
            "warnings": [_sanitize_text(w) for w in warnings],
        }
        restore_text = _build_restore_doc(manifest, secrets_zip_dest is not None)
        restore_path = stage / "恢复说明.md"
        restore_path.write_text(restore_text, encoding="utf-8")
        manifest["files"].append({
            "path": "恢复说明.md",
            "bytes": restore_path.stat().st_size,
            "sha256": _sha256_file(restore_path),
        })
        (stage / "manifest.json").write_text(
            json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )

        # staging 全部就绪后再清理 sync_dir 受控项并写入
        _clear_managed_sync_entries(sync_dir, old_manifest)
        for item in manifest["files"]:
            rel = item["path"]
            src = stage / Path(*rel.split("/"))
            dst = sync_dir / Path(*rel.split("/"))
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        shutil.copy2(stage / "manifest.json", sync_dir / "manifest.json")

        if secrets_zip_stage is not None and secrets_zip_dest is not None:
            shutil.copy2(secrets_zip_stage, secrets_zip_dest)
            _chmod_if_posix(secrets_zip_dest, 0o600)

        gi_updated = _ensure_gitignore(sync_dir)

    return ExportResult(
        sync_dir=sync_dir,
        file_count=len(manifest["files"]) + 1,
        plugin_names=tuple(p["name"] for p in plugin_entries),
        secrets_zip=secrets_zip_dest,
        secret_count=len(secret_items),
        gitignore_updated=gi_updated,
        warnings=tuple(manifest["warnings"]),
    )


def _rewrite_link_deps(pkg_text: str, dsh_home: Path) -> str:
    data = json.loads(pkg_text)
    deps = data.get("dependencies")
    if isinstance(deps, dict):
        for key, value in list(deps.items()):
            if isinstance(value, str) and value.startswith("link:"):
                pl_name = _dep_key_to_name(key)
                target = (dsh_home / PLUGINS_RESTORE_DIR / pl_name).as_posix()
                deps[key] = f"link:{target}"
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _backup_before_import(dsh_home: Path, secret_targets: list[Path]) -> Path | None:
    profile_dir = dsh_home / "profiles" / "desktop"
    candidates: list[tuple[Path, str]] = []
    for p, rel in (
        (dsh_home / ".credentials.yaml", "dsh/.credentials.yaml"),
        (dsh_home / "cordis.patch.yml", "dsh/cordis.patch.yml"),
        (profile_dir / "cordis.patch.yml", "dsh/profiles/desktop/cordis.patch.yml"),
        (profile_dir / "package.json", "dsh/profiles/desktop/package.json"),
        (profile_dir / "pnpm-lock.yaml", "dsh/profiles/desktop/pnpm-lock.yaml"),
        (profile_dir / "pnpm-workspace.yaml", "dsh/profiles/desktop/pnpm-workspace.yaml"),
    ):
        if p.is_file() and not linked(p):
            candidates.append((p, rel))
    seen = {p.resolve() for p, _ in candidates}
    for sp in secret_targets:
        if sp.is_file() and not linked(sp) and sp.resolve() not in seen:
            seen.add(sp.resolve())
            try:
                rel = sp.relative_to(dsh_home).as_posix()
            except ValueError:
                rel = sp.name
            candidates.append((sp, rel))
    if not candidates:
        return None
    bak_root = profile_dir / "bak_config"
    bak_root.mkdir(parents=True, exist_ok=True)
    bak_dir = _unique_path(bak_root, f"dsh-config-backup-{_local_stamp()}")
    bak_dir.mkdir(parents=True, exist_ok=True)
    _chmod_if_posix(bak_dir, 0o700)
    for src, rel in candidates:
        dst = bak_dir / Path(*rel.split("/"))
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        if is_secret_filename(src.name):
            _chmod_if_posix(dst, 0o600)
    return bak_dir


def import_dsh_config(
    sync_dir: Path,
    dsh_home: Path,
    *,
    secrets_zip: Path | None = None,
    restore_configs: bool = True,
    restore_models: bool = True,
    restore_skills: bool = True,
    restore_plugins: bool = True,
    restore_secrets: bool = True,
    overwrite_secrets: bool = False,
) -> ImportResult:
    sync_dir = Path(sync_dir)
    dsh_home = Path(dsh_home)
    if not sync_dir.is_dir():
        raise Stop(f"未找到同步目录：{sync_dir}")
    manifest_path = sync_dir / "manifest.json"
    if not manifest_path.is_file() or linked(manifest_path):
        raise Stop("同步目录缺少 manifest.json")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Stop(f"manifest.json 格式无效：{exc}") from exc
    if manifest.get("packer") != PACKER_ID:
        raise Stop("manifest.json 的 packer 不匹配（仅支持 RepoRelay 导出的目录）")

    # 1. 全量校验 manifest 文件 sha256 与路径安全（任一失败整体拒绝，不碰 dsh_home）
    entries = manifest.get("files")
    if not isinstance(entries, list):
        raise Stop("manifest.json 缺少有效的 files 清单")
    verified_files: list[tuple[str, Path]] = []
    for item in entries:
        if not isinstance(item, dict):
            raise Stop("manifest.json 存在无效条目")
        clean = _validate_safe_rel(item.get("path", ""))
        _check_no_internal_links(sync_dir, clean)
        fp = sync_dir / Path(*clean.split("/"))
        if not fp.is_file() or linked(fp):
            raise Stop(f"同步目录缺少或无法读取文件：{clean}")
        expected_sha = item.get("sha256")
        if not isinstance(expected_sha, str) or _sha256_file(fp) != expected_sha:
            raise Stop(f"文件 SHA-256 校验失败：{clean}")
        verified_files.append((clean, fp))

    # 2. 全量扫描密钥压缩包（zip-slip、symlink、允许前缀）
    chosen_zip = Path(secrets_zip) if secrets_zip else (find_latest_secrets_zip(sync_dir) if restore_secrets else None)
    secret_plan: list[tuple[zipfile.ZipInfo, str, str, Path]] = []
    if restore_secrets and chosen_zip is not None:
        raw_items = _scan_secrets_zip(chosen_zip)
        for info, clean in raw_items:
            kind, target = _allowed_secret_target(dsh_home, clean)
            if kind == "skill" and not restore_skills:
                continue
            if kind == "plugin" and not restore_plugins:
                continue
            secret_plan.append((info, clean, kind, target))

    # 3. 覆盖前自动备份
    dsh_home.mkdir(parents=True, exist_ok=True)
    to_overwrite_secrets = [t for _i, _c, _k, t in secret_plan if t.exists() and overwrite_secrets]
    backup_dir = _backup_before_import(dsh_home, to_overwrite_secrets)

    restored_count = 0
    restored_secrets: list[str] = []
    kept_secrets: list[str] = []
    warnings: list[str] = []

    # 4. 恢复展开目录文件
    plugin_dirs_touched: set[str] = set()
    for clean, src in verified_files:
        if clean in ("恢复说明.md",):
            continue
        if clean.startswith("dsh/profiles/desktop/") or clean == "dsh/cordis.patch.yml":
            if not restore_configs:
                continue
            dest = dsh_home / Path(*clean.split("/")[1:])
            dest.parent.mkdir(parents=True, exist_ok=True)
            if clean.endswith("cordis.patch.yml"):
                text = rewrite_dsh_paths(src.read_text(encoding="utf-8"), dsh_home)
                if clean == "dsh/profiles/desktop/cordis.patch.yml" and not restore_models:
                    if dest.is_file() and not linked(dest):
                        text = merge_kept_model_rows(text, dest.read_text(encoding="utf-8"))
                    else:
                        text, _ = strip_top_level_rows(text, MODEL_ROWS_TO_DROP)
                dest.write_text(text, encoding="utf-8")
            elif clean == "dsh/profiles/desktop/package.json":
                dest.write_text(_rewrite_link_deps(src.read_text(encoding="utf-8"), dsh_home), encoding="utf-8")
            else:
                shutil.copy2(src, dest)
            restored_count += 1
        elif clean.startswith(("dsh/skills/", "dsh/skill-groups/")):
            if not restore_skills:
                continue
            dest = dsh_home / Path(*clean.split("/")[1:])
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            restored_count += 1
        elif clean.startswith("plugins/"):
            if not restore_plugins:
                continue
            parts = clean.split("/")
            if len(parts) < 3:
                continue
            pl_name = parts[1]
            plugin_dirs_touched.add(pl_name)
            dest = dsh_home / PLUGINS_RESTORE_DIR / Path(*parts[1:])
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
            restored_count += 1

    # 5. 按保护规则恢复密钥文件（默认绝不覆盖已有文件）
    if restore_secrets and chosen_zip is not None and secret_plan:
        with zipfile.ZipFile(chosen_zip, "r") as zf:
            for info, clean, _kind, target in secret_plan:
                if target.exists() and not overwrite_secrets:
                    kept_secrets.append(clean)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src_fh, target.open("wb") as dst_fh:
                    shutil.copyfileobj(src_fh, dst_fh)
                _chmod_if_posix(target, 0o600)
                restored_secrets.append(clean)
                restored_count += 1
        if kept_secrets:
            warnings.append(f"已保留本机 {len(kept_secrets)} 个已有密钥文件（未覆盖）")

    # 6. 写入兼容 dsh-config-pack/index.js 的待安装插件清单
    pending_path = None
    plugins_queued: list[str] = []
    if restore_plugins:
        manifest_plugins = {
            p["name"]: p.get("packageName")
            for p in manifest.get("plugins", [])
            if isinstance(p, dict) and isinstance(p.get("name"), str)
        }
        queue_entries = []
        for pl_name in sorted(plugin_dirs_touched):
            pl_dir = dsh_home / PLUGINS_RESTORE_DIR / pl_name
            pkg_name = _read_package_name(pl_dir) or manifest_plugins.get(pl_name) or pl_name
            queue_entries.append({
                "name": pl_name,
                "packageName": pkg_name,
                "dir": str(pl_dir),
            })
            plugins_queued.append(pl_name)
        if queue_entries:
            pending_path = dsh_home / PENDING_INSTALL_FILE
            payload = {
                "version": 1,
                "createdAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "plugins": queue_entries,
            }
            pending_path.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )

    return ImportResult(
        dsh_home=dsh_home,
        backup_dir=backup_dir,
        restored_count=restored_count,
        restored_secrets=tuple(restored_secrets),
        kept_secrets=tuple(kept_secrets),
        plugins_queued=tuple(plugins_queued),
        pending_install_file=pending_path,
        warnings=tuple(warnings),
    )
