"""DragonMC Launcher 的 Java 环境管理器 (跨平台)。

职责:
  1. 规范数据目录, 下载的 Java 统一存放在 ``<数据目录>/jdk/`` 下;
  2. 扫描系统已安装的 JDK, 执行 ``<java_path> -version`` 并解析主版本号;
  3. 依据 Minecraft 版本匹配所需的 Java 主版本 (8 / 16 / 17 / 21);
  4. 本地缺失时通过 Adoptium API 自动下载、解压、授权。

整个模块只依赖标准库, 且所有平台判断统一使用 :func:`platform.system`,
不包含任何硬编码的用户数据路径。
"""

from __future__ import annotations

import logging
import os
import platform
import re
import shutil
import subprocess
import tarfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional, Tuple

logger = logging.getLogger(__name__)

APP_NAME = "DragonMC"

# Adoptium (Eclipse Temurin) 二进制下载接口
ADOPTIUM_URL = (
    "https://api.adoptium.net/v3/binary/latest/{version}/ga/{os}/{arch}"
    "/jdk/hotspot/normal/eclipse"
)

# 各平台默认可能安装 JDK 的目录 (仅用作扫描来源, 不含用户数据)
_WINDOWS_JDK_DIRS: Tuple[str, ...] = (
    r"C:\Program Files\Java",
    r"C:\Program Files\Eclipse Adoptium",
)
_MACOS_JDK_DIR = "/Library/Java/JavaVirtualMachines"
_LINUX_JDK_DIR = "/usr/lib/jvm"

# `java -version` 输出形如:
#   openjdk version "1.8.0_382"
#   openjdk version "17.0.9" 2023-10-17
# 该正则同时兼容 1.8.0_xxx 与 17.0.x, 直接提取主版本号 (8 / 17 / 21 ...)。
_MAJOR_RE = re.compile(
    r'version\s+"(?:1\.(?P<legacy>\d+)|(?P<modern>\d+))',
    re.IGNORECASE,
)
# 用于拿到完整的版本字符串 (例如 "1.8.0_382")
_VERSION_LINE_RE = re.compile(r'version\s+"(?P<version>[^"]+)"', re.IGNORECASE)

# Java 主版本常量
JAVA_8 = 8
JAVA_16 = 16
JAVA_17 = 17
JAVA_21 = 21

__all__ = [
    "JavaInstallation",
    "JavaManagerError",
    "JavaNotFoundError",
    "JavaDownloadError",
    "get_data_dir",
    "get_jdk_dir",
    "parse_java_version",
    "parse_java_major",
    "read_java_version",
    "scan_java_installations",
    "required_java_majors",
    "get_java_for_mc",
    "adoptium_os",
    "adoptium_arch",
    "build_download_url",
    "download_and_install_java",
    "extract_archive",
    "find_java_bin",
    "main",
]


# ---------------------------------------------------------------------------
# 异常
# ---------------------------------------------------------------------------

class JavaManagerError(RuntimeError):
    """Java 环境管理相关错误的基类。"""


class JavaNotFoundError(JavaManagerError):
    """找不到 (或无法获取) 满足要求的 Java 运行时。"""


class JavaDownloadError(JavaManagerError):
    """自动下载 / 解压 / 安装 Java 失败。"""


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class JavaInstallation:
    """一个已发现的 Java 运行时。"""

    path: Path      # bin/java (或 bin/java.exe) 的真实路径
    version: str    # 完整版本字符串, 例如 "1.8.0_382" / "17.0.9"
    major: int      # 主版本号, 例如 8 / 17 / 21

    def __str__(self) -> str:
        return f"Java {self.version} (major {self.major}) @ {self.path}"


# ---------------------------------------------------------------------------
# 数据目录
# ---------------------------------------------------------------------------

def get_data_dir() -> Path:
    """返回跨平台统一的数据目录。

    Windows : ``%APPDATA%/DragonMC``
    macOS   : ``~/Library/Application Support/DragonMC``
    Linux   : ``~/.local/share/DragonMC``
    """
    system = platform.system()
    if system == "Windows":
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
        return base / APP_NAME
    if system == "Darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    # Linux 以及其他类 Unix 系统
    return Path.home() / ".local" / "share" / APP_NAME


def get_jdk_dir() -> Path:
    """下载的 Java 统一存放目录: ``<数据目录>/jdk/``。"""
    return get_data_dir() / "jdk"


# ---------------------------------------------------------------------------
# 版本解析
# ---------------------------------------------------------------------------

def parse_java_major(output: str) -> Optional[int]:
    """从 ``java -version`` 输出中解析主版本号。

    同时兼容 ``1.8.0_xxx`` 与 ``17.0.x`` 两种格式。
    """
    match = _MAJOR_RE.search(output or "")
    if not match:
        return None
    if match.group("legacy") is not None:
        return int(match.group("legacy"))
    return int(match.group("modern"))


def parse_java_version(output: str) -> Optional[Tuple[str, int]]:
    """解析 ``java -version`` 输出, 返回 ``(完整版本字符串, 主版本号)``。"""
    match = _VERSION_LINE_RE.search(output or "")
    major = parse_java_major(output or "")
    if not match or major is None:
        return None
    return match.group("version"), major


def read_java_version(java_bin: Path) -> Optional[Tuple[str, int]]:
    """执行 ``<java_bin> -version`` 并解析版本, 失败时返回 ``None``。

    ``java -version`` 按约定把版本信息写到 stderr, 这里同时兼容 stderr/stdout。
    """
    if isinstance(java_bin, str):
        java_bin = Path(java_bin)
    try:
        completed = subprocess.run(
            [str(java_bin), "-version"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.debug("执行 %s -version 失败: %s", java_bin, exc)
        return None

    output = (completed.stderr or "") + "\n" + (completed.stdout or "")
    parsed = parse_java_version(output)
    if parsed is None:
        logger.debug("无法解析 Java 版本输出: %r", output.strip())
    return parsed


# ---------------------------------------------------------------------------
# 本地扫描
# ---------------------------------------------------------------------------

def _java_exe_name() -> str:
    return "java.exe" if platform.system() == "Windows" else "java"


def _jdk_scan_roots() -> list[Path]:
    """返回本平台需要扫描的 JDK 根目录 (含已下载目录)。"""
    system = platform.system()
    roots: list[Path] = []
    if system == "Windows":
        roots.extend(Path(p) for p in _WINDOWS_JDK_DIRS)
    elif system == "Darwin":
        roots.append(Path(_MACOS_JDK_DIR))
    else:
        roots.append(Path(_LINUX_JDK_DIR))
    # 已下载的 JDK 也应参与匹配, 避免重复下载
    roots.append(get_jdk_dir())
    return roots


def _iter_java_bins(root: Path) -> Iterable[Path]:
    """遍历某个根目录下所有 ``bin/java`` 候选路径。"""
    if not root.is_dir():
        return
    exe = _java_exe_name()
    for candidate in root.rglob(exe):
        if candidate.is_file() and candidate.parent.name == "bin":
            yield candidate


def _version_sort_key(version: str) -> Tuple[int, ...]:
    numbers = re.findall(r"\d+", version)
    return tuple(int(n) for n in numbers) if numbers else (0,)


def scan_java_installations() -> list[JavaInstallation]:
    """扫描系统已安装 (以及已下载) 的 Java, 返回去重后的列表。"""
    installations: list[JavaInstallation] = []
    seen: set[Path] = set()

    for root in _jdk_scan_roots():
        logger.debug("扫描 JDK 目录: %s", root)
        for java_bin in _iter_java_bins(root):
            try:
                resolved = java_bin.resolve()
            except OSError:
                continue
            if resolved in seen:
                continue
            seen.add(resolved)

            parsed = read_java_version(resolved)
            if parsed is None:
                logger.debug("跳过无法识别的 Java: %s", resolved)
                continue

            version, major = parsed
            installation = JavaInstallation(path=resolved, version=version, major=major)
            installations.append(installation)
            logger.info("发现 %s", installation)

    installations.sort(key=lambda item: (item.major, _version_sort_key(item.version)))
    return installations


# ---------------------------------------------------------------------------
# Minecraft 版本 -> Java 主版本
# ---------------------------------------------------------------------------

def _parse_mc_version(mc_version: str) -> Tuple[int, ...]:
    """把 ``1.20.4`` 解析为 ``(1, 20, 4)``。"""
    match = re.match(r"^\s*(\d+(?:\.\d+)*)", str(mc_version))
    if not match:
        raise ValueError(f"无法解析的 Minecraft 版本号: {mc_version!r}")
    return tuple(int(part) for part in match.group(1).split("."))


def _compare_versions(left: Tuple[int, ...], right: Tuple[int, ...]) -> int:
    """按元组比较版本, 短的一方补 0 (1.17 == 1.17.0)。"""
    length = max(len(left), len(right))
    padded_left = left + (0,) * (length - len(left))
    padded_right = right + (0,) * (length - len(right))
    return (padded_left > padded_right) - (padded_left < padded_right)


def required_java_majors(mc_version: str) -> list[int]:
    """返回某个 Minecraft 版本可接受的 Java 主版本, 按优先级从高到低排列。"""
    version = _parse_mc_version(mc_version)
    if _compare_versions(version, (1, 16, 5)) <= 0:
        return [JAVA_8]
    if _compare_versions(version, (1, 18, 1)) <= 0:
        return [JAVA_17, JAVA_16]
    if _compare_versions(version, (1, 20, 4)) <= 0:
        return [JAVA_17]
    return [JAVA_21]


def _best_installation(
    installations: Iterable[JavaInstallation], major: int
) -> Optional[JavaInstallation]:
    matches = [item for item in installations if item.major == major]
    if not matches:
        return None
    return max(matches, key=lambda item: _version_sort_key(item.version))


# ---------------------------------------------------------------------------
# Adoptium 下载
# ---------------------------------------------------------------------------

_OS_MAP = {"Windows": "windows", "Darwin": "mac", "Linux": "linux"}
_ARCH_MAP = {
    "arm64": "aarch64",
    "aarch64": "aarch64",
    "x86_64": "x64",
    "amd64": "x64",
    "x86": "x86",
    "i386": "x86",
    "i686": "x86",
    "armv7l": "arm",
    "arm": "arm",
}


def adoptium_os() -> str:
    """把 ``platform.system()`` 映射为 Adoptium 的 os 片段。"""
    system = platform.system()
    try:
        return _OS_MAP[system]
    except KeyError:
        raise JavaDownloadError(f"Adoptium 不支持的操作系统: {system}") from None


def adoptium_arch() -> str:
    """把 ``platform.machine()`` 映射为 Adoptium 的 arch 片段。"""
    machine = platform.machine().lower()
    try:
        return _ARCH_MAP[machine]
    except KeyError:
        raise JavaDownloadError(
            f"Adoptium 不支持的 CPU 架构: {platform.machine()}"
        ) from None


def build_download_url(major: int) -> str:
    """构造 Adoptium 下载地址。"""
    return ADOPTIUM_URL.format(
        version=major, os=adoptium_os(), arch=adoptium_arch()
    )


def _archive_filename(major: int) -> str:
    suffix = ".zip" if platform.system() == "Windows" else ".tar.gz"
    return f"java-{major}{suffix}"


def _download_file(url: str, destination: Path) -> Path:
    """流式下载 :paramref:`url` 到 :paramref:`destination`。"""
    logger.info("开始下载 Java: %s", url)
    destination.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(
        url, headers={"User-Agent": f"{APP_NAME}-Launcher/1.0"}
    )
    try:
        with urllib.request.urlopen(request, timeout=120) as response, \
                destination.open("wb") as handle:
            shutil.copyfileobj(response, handle)
    except (urllib.error.URLError, OSError) as exc:
        raise JavaDownloadError(f"下载 Java 失败: {url}: {exc}") from exc
    logger.info("下载完成: %s (%d 字节)", destination, destination.stat().st_size)
    return destination


# ---------------------------------------------------------------------------
# 解压与权限处理
# ---------------------------------------------------------------------------

def _is_within(base: Path, target: Path) -> bool:
    try:
        target.relative_to(base)
        return True
    except ValueError:
        return False


def _extract_zip(archive: Path, destination: Path) -> None:
    with zipfile.ZipFile(archive) as zf:
        base = destination.resolve()
        for member in zf.infolist():
            target = (destination / member.filename).resolve()
            if not _is_within(base, target):
                raise JavaDownloadError(f"压缩包包含非法路径: {member.filename}")
            zf.extract(member, destination)


def _extract_tar(archive: Path, destination: Path) -> None:
    with tarfile.open(archive, "r:gz") as tf:
        base = destination.resolve()
        for member in tf.getmembers():
            target = (destination / member.name).resolve()
            if not _is_within(base, target):
                raise JavaDownloadError(f"压缩包包含非法路径: {member.name}")
            # 软链接的 linkname 相对于链接所在目录; 硬链接相对于压缩包根目录。
            if member.issym():
                link_base = (destination / member.name).parent
                link_target = (link_base / member.linkname).resolve()
            elif member.islnk():
                link_target = (destination / member.linkname).resolve()
            else:
                link_target = None
            if link_target is not None and not _is_within(base, link_target):
                raise JavaDownloadError(f"压缩包含非法链接: {member.name}")
            try:
                tf.extract(member, destination, filter="tar")
            except TypeError:  # Python < 3.12 不支持 filter 参数
                tf.extract(member, destination)


def extract_archive(archive: Path, destination: Path) -> Path:
    """把 Java 压缩包解压到 :paramref:`destination`。

    Windows 使用 zipfile 解压 ``.zip``, macOS/Linux 使用 tarfile 解压 ``.tar.gz``。
    """
    archive = Path(archive)
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    logger.info("解压 Java: %s -> %s", archive, destination)

    name = archive.name.lower()
    try:
        if name.endswith(".zip"):
            _extract_zip(archive, destination)
        elif name.endswith((".tar.gz", ".tgz")):
            _extract_tar(archive, destination)
        else:
            raise JavaDownloadError(f"不支持的压缩包格式: {archive}")
    except (zipfile.BadZipFile, tarfile.TarError, OSError) as exc:
        raise JavaDownloadError(f"解压 Java 失败: {archive}: {exc}") from exc
    return destination


def find_java_bin(root: Path) -> Optional[Path]:
    """在解压目录中定位 ``bin/java`` (真实路径)。"""
    root = Path(root)
    exe = _java_exe_name()
    for candidate in root.rglob(exe):
        if candidate.is_file() and candidate.parent.name == "bin":
            return candidate
    return None


def _apply_permissions(java_bin: Path) -> None:
    """Linux/macOS 下为 java 可执行文件赋予执行权限。"""
    if platform.system() in ("Linux", "Darwin"):
        os.chmod(java_bin, 0o755)
        logger.info("已设置执行权限 (0o755): %s", java_bin)


def _remove_macos_quarantine(java_home: Path) -> None:
    """macOS 下清除解压产生的隔离属性, 避免首次运行被拦截。"""
    if platform.system() != "Darwin":
        return
    subprocess.run(
        ["xattr", "-d", "com.apple.quarantine", "-r", str(java_home)],
        capture_output=True,
    )
    logger.info("已尝试清除 macOS 隔离属性: %s", java_home)


def download_and_install_java(major: int) -> JavaInstallation:
    """从 Adoptium 下载指定主版本的 Java 并解压安装到 ``<数据目录>/jdk/``。"""
    jdk_dir = get_jdk_dir()
    jdk_dir.mkdir(parents=True, exist_ok=True)

    url = build_download_url(major)
    archive = jdk_dir / _archive_filename(major)
    _download_file(url, archive)

    extract_root = jdk_dir / f"jdk-{major}"
    if extract_root.exists():
        logger.info("移除旧版本目录: %s", extract_root)
        shutil.rmtree(extract_root)
    extract_archive(archive, extract_root)

    java_bin = find_java_bin(extract_root)
    if java_bin is None:
        raise JavaDownloadError(f"解压后未找到 bin/java: {extract_root}")
    java_bin = java_bin.resolve()

    _apply_permissions(java_bin)
    _remove_macos_quarantine(java_bin.parent.parent)

    parsed = read_java_version(java_bin)
    if parsed is None:
        raise JavaDownloadError(f"无法解析已下载 Java 的版本: {java_bin}")
    version, actual_major = parsed
    if actual_major != major:
        logger.warning(
            "下载的 Java 主版本 (%s) 与请求 (%s) 不一致", actual_major, major
        )

    try:
        archive.unlink()
    except OSError:
        pass

    installation = JavaInstallation(path=java_bin, version=version, major=actual_major)
    logger.info("Java 安装完成: %s", installation)
    return installation


# ---------------------------------------------------------------------------
# 对外的 MC 版本 -> Java 路径
# ---------------------------------------------------------------------------

def get_java_for_mc(mc_version: str) -> str:
    """返回适配指定 Minecraft 版本的 java 可执行文件路径。

    优先使用本地已安装/已下载的 Java; 缺失时自动下载; 仍无法满足则抛出
    :class:`JavaNotFoundError`。
    """
    majors = required_java_majors(mc_version)
    installations = scan_java_installations()
    logger.info(
        "MC %s 需要 Java %s, 本地已发现主版本: %s",
        mc_version,
        majors,
        [item.major for item in installations],
    )

    for major in majors:
        installation = _best_installation(installations, major)
        if installation is not None:
            logger.info("MC %s 选用 %s", mc_version, installation)
            return str(installation.path)

    preferred = majors[0]
    logger.info("本地缺少 Java %s, 尝试自动下载 (MC %s)", preferred, mc_version)
    try:
        installation = download_and_install_java(preferred)
    except JavaManagerError as exc:
        raise JavaNotFoundError(
            f"找不到适用于 Minecraft {mc_version} 的 Java {majors}, "
            f"且自动下载失败: {exc}"
        ) from exc
    return str(installation.path)


# ---------------------------------------------------------------------------
# 测试 / 演示入口
# ---------------------------------------------------------------------------

def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    installations = scan_java_installations()
    print(f"当前系统: {platform.system()} / {platform.machine()}")
    print(f"数据目录: {get_data_dir()}")
    print(f"扫描到 {len(installations)} 个 Java:")
    for installation in installations:
        print(f"  - {installation}")
    if not installations:
        print("  (未发现任何 Java)")

    print("\n匹配 Minecraft 1.20.1 所需 Java:")
    try:
        print(f"  {get_java_for_mc('1.20.1')}")
    except JavaNotFoundError as exc:
        print(f"  JavaNotFoundError: {exc}")


if __name__ == "__main__":
    main()
