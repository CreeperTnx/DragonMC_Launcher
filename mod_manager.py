"""DragonMC Launcher 模组管理模块。

职责:
1. 扫描 mods 目录, 解析 Fabric / Quilt / Forge 模组的元数据 (modId、版本、支持的 MC 版本等);
2. 启用 / 禁用模组 (通过 ``.disabled`` 后缀重命名, 不删除原文件);
3. 检测冲突与重复 (相同 modId 多版本);
4. 判断模组是否兼容某个 Minecraft 版本;
5. 从 Modrinth 下载模组 (复用 downloader 模块)。
"""

from __future__ import annotations

import json
import logging
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import downloader
from java_manager import get_data_dir

logger = logging.getLogger(__name__)

# 禁用模组的文件后缀
DISABLED_SUFFIX = ".disabled"

MODRINTH_API = "https://api.modrinth.com/v2"

# 模组元数据在 jar (zip) 内的位置与对应的加载器
_METADATA_SOURCES: Tuple[Tuple[str, str], ...] = (
    ("fabric.mod.json", "fabric"),
    ("quilt.mod.json", "quilt"),
    ("META-INF/mods.toml", "forge"),
    ("mcmod.info", "forge"),
)

__all__ = [
    "Mod",
    "parse_mod",
    "scan_mods",
    "enable_mod",
    "disable_mod",
    "set_mod_enabled",
    "find_conflicts",
    "is_mod_compatible",
    "get_default_mods_dir",
    "download_modrinth",
]


@dataclass
class Mod:
    """一个已解析的模组。"""

    mod_id: str
    name: str
    version: str
    loader: str                              # fabric / quilt / forge / unknown
    source_file: Path
    enabled: bool = True
    description: str = ""
    authors: List[str] = field(default_factory=list)
    homepage: Optional[str] = None
    mc_versions: List[str] = field(default_factory=list)  # 版本谓词 / Maven 范围
    raw: Dict[str, Any] = field(default_factory=dict)

    def __str__(self) -> str:
        state = "启用" if self.enabled else "禁用"
        return (
            f"[{self.loader}] {self.name} ({self.mod_id}) v{self.version} "
            f"- {state} - {self.source_file.name}"
        )


# ---------------------------------------------------------------------------
# 数据目录
# ---------------------------------------------------------------------------

def get_default_mods_dir() -> Path:
    """返回默认的 mods 目录: <DragonMC 数据目录>/mods。"""
    return get_data_dir() / "mods"


# ---------------------------------------------------------------------------
# 版本谓词解析 (Fabric 谓词语法 + Maven 版本范围)
# ---------------------------------------------------------------------------

def _version_tuple(value: str) -> Tuple[int, ...]:
    """把 ``1.20.1`` 解析成整数元组, 非数字部分被忽略。"""
    return tuple(int(part) for part in re.findall(r"\d+", value))


def _pad(a: Tuple[int, ...], b: Tuple[int, ...]) -> Tuple[Tuple[int, ...], Tuple[int, ...]]:
    length = max(len(a), len(b))
    return a + (0,) * (length - len(a)), b + (0,) * (length - len(b))


def _cmp(a: Tuple[int, ...], b: Tuple[int, ...]) -> int:
    pa, pb = _pad(a, b)
    return (pa > pb) - (pa < pb)


def _bump_minor(version: Tuple[int, ...]) -> Tuple[int, ...]:
    major = version[0] if version else 0
    minor = version[1] if len(version) > 1 else 0
    return (major, minor + 1, 0)


def _bump_caret(version: Tuple[int, ...]) -> Tuple[int, ...]:
    """对应 ^ 语义: 找到第一个非零位 (major 之后) 并进位。"""
    if not version:
        return (1, 0, 0)
    index = 0
    for index, part in enumerate(version):
        if part != 0 or index == 0:
            if index == 0:
                continue
            break
    bumped = list(version)
    bumped[index] += 1
    for i in range(index + 1, len(bumped)):
        bumped[i] = 0
    return tuple(bumped)


def _fabric_atom_satisfied(target: Tuple[int, ...], atom: str) -> bool:
    atom = atom.strip()
    if not atom or atom == "*":
        return True

    for operator in (">=", "<=", "=", ">", "<"):
        if atom.startswith(operator):
            reference = _version_tuple(atom[len(operator):])
            cmp_result = _cmp(target, reference)
            if operator == ">=":
                return cmp_result >= 0
            if operator == "<=":
                return cmp_result <= 0
            if operator == ">":
                return cmp_result > 0
            if operator == "<":
                return cmp_result < 0
            return cmp_result == 0

    if atom.startswith("~"):
        reference = _version_tuple(atom[1:])
        return _cmp(target, reference) >= 0 and _cmp(target, _bump_minor(reference)) < 0

    if atom.startswith("^"):
        reference = _version_tuple(atom[1:])
        return _cmp(target, reference) >= 0 and _cmp(target, _bump_caret(reference)) < 0

    # 裸版本 (可能含 x/X 通配), 按前缀匹配
    reference = _version_tuple(atom.replace("x", "0").replace("X", "0"))
    wildcards = atom.count("x") + atom.count("X")
    significant = max(0, len(reference) - wildcards)
    prefix = reference[:significant]
    return target[:len(prefix)] == prefix


def _fabric_predicate_satisfied(target: Tuple[int, ...], predicate: str) -> bool:
    # 逗号分隔表示 OR, 空格分隔表示 AND
    alternatives = predicate.split(",")
    return any(
        all(_fabric_atom_satisfied(target, atom) for atom in alternative.split())
        for alternative in alternatives
    )


def _maven_range_satisfied(target: Tuple[int, ...], range_str: str) -> bool:
    text = range_str.strip()
    if text in ("", "*"):
        return True

    if text.startswith(("[", "(")) and text.endswith(("]", ")")):
        lower_inclusive = text[0] == "["
        upper_inclusive = text[-1] == "]"
        inner = text[1:-1]
        parts = [p.strip() for p in inner.split(",")]
        if len(parts) == 1 and parts[0]:
            reference = _version_tuple(parts[0])
            return lower_inclusive and upper_inclusive and _cmp(target, reference) == 0
        lower_raw, upper_raw = parts[0], parts[1] if len(parts) > 1 else ""
        if lower_raw:
            reference = _version_tuple(lower_raw)
            cmp_result = _cmp(target, reference)
            if not (cmp_result > 0 or (lower_inclusive and cmp_result == 0)):
                return False
        if upper_raw:
            reference = _version_tuple(upper_raw)
            cmp_result = _cmp(target, reference)
            if not (cmp_result < 0 or (upper_inclusive and cmp_result == 0)):
                return False
        return True

    # 非范围形式, 退化为前缀匹配
    return _fabric_atom_satisfied(target, text)


def predicate_satisfied(mc_version: str, predicate: str) -> bool:
    """判断 ``mc_version`` 是否满足版本谓词 (Fabric 谓词或 Maven 范围)。"""
    target = _version_tuple(mc_version)
    text = (predicate or "").strip()
    if text in ("", "*"):
        return True
    if text.startswith(("[", "(")):
        return _maven_range_satisfied(target, predicate)
    return _fabric_predicate_satisfied(target, predicate)


# ---------------------------------------------------------------------------
# 元数据解析
# ---------------------------------------------------------------------------

def _read_zip_member(zip_file: zipfile.ZipFile, name: str) -> Optional[str]:
    try:
        with zip_file.open(name) as member:
            return member.read().decode("utf-8", errors="replace")
    except KeyError:
        return None


def _parse_fabric_metadata(data: str, source_file: Path) -> Optional[Mod]:
    try:
        meta = json.loads(data)
    except json.JSONDecodeError:
        logger.warning("无法解析 fabric.mod.json: %s", source_file)
        return None

    mod_id = str(meta.get("id") or "").strip()
    if not mod_id:
        return None

    depends = meta.get("depends") or {}
    mc_predicate = depends.get("minecraft") if isinstance(depends, dict) else None
    mc_versions: List[str] = []
    if isinstance(mc_predicate, list):
        mc_versions = [str(item) for item in mc_predicate]
    elif mc_predicate:
        mc_versions = [str(mc_predicate)]

    authors = meta.get("authors") or []
    if isinstance(authors, list):
        authors = [str(a) for a in authors if a]
    else:
        authors = [str(authors)] if authors else []

    contact = meta.get("contact") or {}
    homepage = None
    if isinstance(contact, dict):
        homepage = contact.get("homepage") or contact.get("sources")

    return Mod(
        mod_id=mod_id,
        name=str(meta.get("name") or mod_id),
        version=str(meta.get("version") or "unknown"),
        loader="fabric",
        source_file=source_file,
        description=str(meta.get("description") or ""),
        authors=authors,
        homepage=homepage,
        mc_versions=mc_versions,
        raw=meta,
    )


def _parse_quilt_metadata(data: str, source_file: Path) -> Optional[Mod]:
    try:
        meta = json.loads(data)
    except json.JSONDecodeError:
        return None
    quilt_loader = (meta.get("quilt_loader") or {}) if isinstance(meta, dict) else {}
    mod_id = str(quilt_loader.get("id") or "").strip()
    if not mod_id:
        return None
    depends = quilt_loader.get("depends") or []
    mc_versions: List[str] = []
    if isinstance(depends, list):
        for item in depends:
            if isinstance(item, dict) and item.get("id") == "minecraft":
                versions = item.get("versions")
                if isinstance(versions, str):
                    mc_versions.append(versions)
                elif isinstance(versions, list):
                    mc_versions.extend(str(v) for v in versions)
    return Mod(
        mod_id=mod_id,
        name=str(quilt_loader.get("metadata", {}).get("name") or mod_id),
        version=str(quilt_loader.get("version") or "unknown"),
        loader="quilt",
        source_file=source_file,
        description=str(quilt_loader.get("metadata", {}).get("description") or ""),
        authors=[],
        homepage=None,
        mc_versions=mc_versions,
        raw=meta,
    )


def _parse_forge_toml(data: str, source_file: Path) -> Optional[Mod]:
    try:
        import tomllib  # Python 3.11+
    except ImportError:  # pragma: no cover - 旧 Python 环境
        try:
            import tomli as tomllib  # type: ignore
        except ImportError:
            logger.warning("缺少 tomllib/tomli, 无法解析 Forge mods.toml: %s", source_file)
            return None

    try:
        meta = tomllib.loads(data)
    except Exception as exc:  # TOML 解析错误
        logger.warning("无法解析 mods.toml (%s): %s", source_file, exc)
        return None

    mods = meta.get("mods") or []
    if not mods:
        return None
    entry = mods[0]
    mod_id = str(entry.get("modId") or "").strip()
    if not mod_id:
        return None

    mc_versions: List[str] = []
    dependencies = meta.get("dependencies") or {}
    for dep_key, dep_list in dependencies.items():
        if not isinstance(dep_list, list):
            continue
        for dep in dep_list:
            if isinstance(dep, dict) and dep.get("modId") == "minecraft":
                version_range = dep.get("versionRange")
                if version_range:
                    mc_versions.append(str(version_range))

    return Mod(
        mod_id=mod_id,
        name=str(entry.get("displayName") or mod_id),
        version=str(entry.get("version") or "unknown"),
        loader="forge",
        source_file=source_file,
        description=str(entry.get("description") or ""),
        authors=[str(a) for a in (entry.get("authors") or []) if a],
        homepage=entry.get("displayURL"),
        mc_versions=mc_versions,
        raw=meta,
    )


def _parse_forge_mcmod_info(data: str, source_file: Path) -> Optional[Mod]:
    try:
        meta = json.loads(data)
    except json.JSONDecodeError:
        return None
    entries = meta if isinstance(meta, list) else [meta]
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        mod_id = str(entry.get("modid") or "").strip()
        if not mod_id:
            continue
        mc_version = entry.get("mcversion")
        return Mod(
            mod_id=mod_id,
            name=str(entry.get("name") or mod_id),
            version=str(entry.get("version") or "unknown"),
            loader="forge",
            source_file=source_file,
            description=str(entry.get("description") or ""),
            authors=[str(a) for a in (entry.get("authorList") or []) if a],
            homepage=entry.get("url"),
            mc_versions=[str(mc_version)] if mc_version else [],
            raw=entry,
        )
    return None


def parse_mod(source_file: Path) -> Optional[Mod]:
    """解析单个 jar 模组文件, 失败返回 None。"""
    source_file = Path(source_file)
    if not source_file.is_file():
        return None

    if not zipfile.is_zipfile(source_file):
        logger.debug("不是有效的 jar/zip: %s", source_file)
        return None

    try:
        with zipfile.ZipFile(source_file) as zip_file:
            names = set(zip_file.namelist())
            for member_name, loader in _METADATA_SOURCES:
                if member_name not in names:
                    continue
                content = _read_zip_member(zip_file, member_name)
                if content is None:
                    continue
                if loader == "fabric":
                    mod = _parse_fabric_metadata(content, source_file)
                elif loader == "quilt":
                    mod = _parse_quilt_metadata(content, source_file)
                elif member_name == "META-INF/mods.toml":
                    mod = _parse_forge_toml(content, source_file)
                else:
                    mod = _parse_forge_mcmod_info(content, source_file)
                if mod is not None:
                    mod.enabled = not source_file.name.endswith(DISABLED_SUFFIX)
                    return mod
    except (zipfile.BadZipFile, OSError) as exc:
        logger.warning("读取模组失败 %s: %s", source_file, exc)
        return None

    logger.debug("未识别的模组元数据: %s", source_file)
    return None


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------

def scan_mods(mods_dir: Path) -> List[Mod]:
    """扫描 mods 目录, 返回已解析的模组列表 (按 mod_id 排序)。"""
    mods_dir = Path(mods_dir)
    if not mods_dir.is_dir():
        logger.info("mods 目录不存在: %s", mods_dir)
        return []

    logger.info("开始扫描 mods 目录: %s", mods_dir)
    mods: List[Mod] = []
    for file_path in sorted(mods_dir.iterdir(), key=lambda p: p.name.lower()):
        name = file_path.name.lower()
        if not (name.endswith(".jar") or name.endswith(".jar" + DISABLED_SUFFIX)):
            continue
        mod = parse_mod(file_path)
        if mod is not None:
            mods.append(mod)

    mods.sort(key=lambda item: (item.mod_id.lower(), item.version))
    logger.info("扫描完成, 共发现 %d 个模组", len(mods))
    return mods


# ---------------------------------------------------------------------------
# 启用 / 禁用
# ---------------------------------------------------------------------------

def disable_mod(source_file: Path) -> Path:
    """禁用模组 (追加 ``.disabled`` 后缀, 不删除文件)。"""
    source_file = Path(source_file)
    target = source_file.with_name(source_file.name + DISABLED_SUFFIX)
    if target.exists():
        return target
    source_file.rename(target)
    logger.info("已禁用模组: %s -> %s", source_file.name, target.name)
    return target


def enable_mod(source_file: Path) -> Path:
    """启用模组 (移除 ``.disabled`` 后缀)。"""
    source_file = Path(source_file)
    if not source_file.name.endswith(DISABLED_SUFFIX):
        return source_file
    target = source_file.with_name(source_file.name[: -len(DISABLED_SUFFIX)])
    if target.exists():
        return target
    source_file.rename(target)
    logger.info("已启用模组: %s -> %s", source_file.name, target.name)
    return target


def set_mod_enabled(source_file: Path, enabled: bool) -> Path:
    """根据 enabled 标志启用或禁用模组, 返回操作后的路径。"""
    return enable_mod(source_file) if enabled else disable_mod(source_file)


# ---------------------------------------------------------------------------
# 冲突与兼容性
# ---------------------------------------------------------------------------

def find_conflicts(mods: Sequence[Mod]) -> List[List[Mod]]:
    """返回存在冲突的模组组 (同一 modId 出现多个文件)。"""
    groups: Dict[str, List[Mod]] = {}
    for mod in mods:
        groups.setdefault(mod.mod_id, []).append(mod)
    return [group for group in groups.values() if len(group) > 1]


def is_mod_compatible(mod: Mod, mc_version: str) -> bool:
    """判断模组是否兼容给定的 Minecraft 版本。

    没有声明 MC 版本约束的模组视为兼容。
    """
    if not mod.mc_versions:
        return True
    return all(predicate_satisfied(mc_version, predicate) for predicate in mod.mc_versions)


# ---------------------------------------------------------------------------
# Modrinth 下载
# ---------------------------------------------------------------------------

def download_modrinth(
    project: str,
    mc_version: str,
    loader: str,
    mods_dir: Path,
    *,
    timeout: float = downloader.DEFAULT_TIMEOUT,
    retries: int = downloader.DEFAULT_RETRIES,
) -> Path:
    """从 Modrinth 下载指定项目的某个模组文件。

    Args:
        project: 项目 slug 或项目 ID, 例如 ``"sodium"``。
        mc_version: Minecraft 版本, 例如 ``"1.20.1"``。
        loader: 加载器, 例如 ``"fabric"`` / ``"forge"`` / ``"quilt"``。
        mods_dir: 保存目录。

    Returns:
        下载后的本地文件路径。

    Raises:
        downloader.DownloadError: 下载失败。
        ValueError: 未找到匹配的版本文件。
    """
    mods_dir = Path(mods_dir)
    mods_dir.mkdir(parents=True, exist_ok=True)

    params = f"?game_versions=%5B%22{mc_version}%22%5D&loaders=%5B%22{loader}%22%5D"
    url = f"{MODRINTH_API}/project/{project}/version{params}"
    versions = downloader.fetch_json(url, timeout=timeout, retries=retries)

    if not isinstance(versions, list) or not versions:
        raise ValueError(f"Modrinth 未找到 {project} 在 {mc_version} ({loader}) 的版本")

    chosen = None
    for entry in versions:
        if not isinstance(entry, dict):
            continue
        files = entry.get("files") or []
        primary = None
        for file_info in files:
            if not isinstance(file_info, dict):
                continue
            if primary is None or file_info.get("primary"):
                primary = file_info
            if file_info.get("primary"):
                break
        if primary is not None:
            chosen = primary
            break

    if chosen is None:
        raise ValueError(f"Modrinth 版本中没有可用的下载文件: {project}")

    file_url = chosen.get("url")
    if not file_url:
        raise ValueError(f"Modrinth 文件缺少下载链接: {project}")

    raw_filename = chosen.get("filename") or Path(file_url).name
    try:
        filename = downloader.safe_component(raw_filename)
    except downloader.DownloadError as exc:
        raise ValueError(f"Modrinth 文件名非法: {raw_filename!r}") from exc

    destination = mods_dir / filename
    downloader.validate_within(mods_dir, destination)

    hashes = chosen.get("hashes") if isinstance(chosen.get("hashes"), dict) else {}
    sha1 = hashes.get("sha1")
    if not isinstance(sha1, str) or len(sha1) != 40 or not downloader.is_hex_digest(sha1):
        raise downloader.DownloadError(
            f"Modrinth 文件 {filename!r} 缺少有效 sha1 校验值, 拒绝下载"
        )
    size = chosen.get("size")

    return downloader.download_file(
        file_url,
        destination,
        sha1=sha1,
        size=size,
        timeout=timeout,
        retries=retries,
    )


# ---------------------------------------------------------------------------
# 测试入口
# ---------------------------------------------------------------------------

def main() -> None:
    import logging as _logging

    _logging.basicConfig(
        level=_logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    import sys

    mods_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else get_default_mods_dir()
    mc_version = sys.argv[2] if len(sys.argv) > 2 else "1.20.1"

    print(f"mods 目录: {mods_dir}")
    mods = scan_mods(mods_dir)

    if not mods:
        print("未找到模组。")
        return

    print(f"\n共 {len(mods)} 个模组 (Minecraft {mc_version}):")
    for mod in mods:
        compatible = is_mod_compatible(mod, mc_version)
        marker = "OK" if compatible else "不兼容"
        print(f"  - {mod} [{marker}]")

    conflicts = find_conflicts(mods)
    if conflicts:
        print("\n检测到冲突:")
        for group in conflicts:
            print(f"  modId={group[0].mod_id}:")
            for mod in group:
                print(f"    - {mod.source_file.name} v{mod.version}")


if __name__ == "__main__":
    main()
