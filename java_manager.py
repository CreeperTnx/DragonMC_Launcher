"""DragonMC Launcher Java 环境管理模块。

职责:
1. 跨平台扫描本机已安装的 JDK, 并将版本统一解析为主版本号整数 (8/17/21 ...);
2. 根据 Minecraft 版本选择并返回最合适的 Java 可执行文件路径;
3. 本地缺少匹配版本时, 从 Eclipse Adoptium (Temurin) 官方 API 自动下载安装。

所有平台差异均通过 ``platform.system()`` 分支处理。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Eclipse Adoptium (Temurin) 官方二进制下载接口
ADOPTIUM_BINARY_URL = (
    "https://api.adoptium.net/v3/binary/latest/"
    "{version}/ga/{os}/{arch}/jdk/hotspot/normal/eclipse"
)

# platform.system() -> Adoptium API 的操作系统标识
_ADOPTIUM_OS = {
    "Windows": "windows",
    "Darwin": "mac",
    "Linux": "linux",
}

_JAVA_BIN_WINDOWS = "java.exe"
_JAVA_BIN_POSIX = "java"

__all__ = [
    "JavaInstallation",
    "required_java_majors",
    "scan_java_installations",
    "get_java_for_mc",
    "install_java",
    "get_data_dir",
    "get_jdk_dir",
]


@dataclass(frozen=True)
class JavaInstallation:
    """一个已检测到的 Java 环境。"""

    path: Path        # java 可执行文件路径
    version: int      # 主版本号, 如 8 / 17 / 21
    raw_version: str  # 原始版本字符串, 如 "17.0.10"

    def __str__(self) -> str:
        return f"Java {self.version} ({self.raw_version}) -> {self.path}"


# ---------------------------------------------------------------------------
# 数据目录
# ---------------------------------------------------------------------------

def get_data_dir() -> Path:
    """返回 DragonMC 的统一数据目录 (可用 DRAGONMC_HOME 覆盖)。"""
    override = os.environ.get("DRAGONMC_HOME") or os.environ.get("DRAGONMC_DATA_DIR")
    if override:
        return Path(override).expanduser()

    system = platform.system()
    home = Path.home()
    if system == "Windows":
        base = os.environ.get("APPDATA")
        return (Path(base) if base else home / "AppData" / "Roaming") / "DragonMC"
    if system == "Darwin":
        return home / "Library" / "Application Support" / "DragonMC"

    # Linux / 其他类 Unix 系统
    base = os.environ.get("XDG_DATA_HOME")
    return (Path(base) if base else home / ".local" / "share") / "DragonMC"


def get_jdk_dir() -> Path:
    """返回启动器托管 JDK 的目录: <DragonMC 数据目录>/jdk。"""
    return get_data_dir() / "jdk"


# ---------------------------------------------------------------------------
# 版本解析
# ---------------------------------------------------------------------------

def _java_bin_name() -> str:
    """当前系统下 java 可执行文件的文件名。"""
    return _JAVA_BIN_WINDOWS if platform.system() == "Windows" else _JAVA_BIN_POSIX


def _parse_major_version(raw_version: str) -> int:
    """把 Java 版本字符串转换为主版本号整数。

    ``1.8.0_392`` -> 8, ``17.0.10`` -> 17, ``21`` -> 21
    """
    raw = raw_version.strip()
    if raw.startswith("1."):
        parts = raw.split(".")
        if len(parts) < 2 or not parts[1].isdigit():
            raise ValueError(f"无法解析 Java 版本: {raw_version!r}")
        return int(parts[1])

    match = re.match(r"(\d+)", raw)
    if not match:
        raise ValueError(f"无法解析 Java 版本: {raw_version!r}")
    return int(match.group(1))


def _parse_mc_version(mc_version: str) -> Tuple[int, int, int]:
    """解析 Minecraft 正式版版本号为 (major, minor, patch)。"""
    text = mc_version.strip()
    if text[:1].lower() == "v":
        text = text[1:]

    match = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?", text)
    if not match:
        raise ValueError(
            f"无法解析 Minecraft 版本号: {mc_version!r} (仅支持 1.20.4 这类正式版版本号)"
        )
    return int(match.group(1)), int(match.group(2)), int(match.group(3) or 0)


def required_java_majors(mc_version: str) -> List[int]:
    """返回某 Minecraft 版本可用的 Java 主版本列表, 按推荐优先级排序。"""
    version = _parse_mc_version(mc_version)

    if version <= (1, 16, 5):
        return [8]
    if version <= (1, 18, 1):
        # 1.17.x 官方推荐 Java 16, 1.18/1.18.1 推荐 Java 17, 两者互相兼容
        return [16, 17] if version < (1, 18, 0) else [17, 16]
    if version <= (1, 20, 4):
        return [17]
    return [21]


# ---------------------------------------------------------------------------
# 扫描本机 Java
# ---------------------------------------------------------------------------

def _query_java_version(java_bin: Path) -> Optional[Tuple[int, str]]:
    """执行 ``java -version`` 并返回 (主版本号, 原始版本字符串)。"""
    creationflags = 0
    if platform.system() == "Windows":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        completed = subprocess.run(
            [str(java_bin), "-version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=creationflags,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("执行 %s -version 失败: %s", java_bin, exc)
        return None

    output = (completed.stdout or "") + (completed.stderr or "")
    match = re.search(r'version\s+"([^"]+)"', output)
    if not match:
        logger.debug("无法识别 %s 的版本输出: %s", java_bin, output.strip())
        return None

    raw_version = match.group(1)
    try:
        return _parse_major_version(raw_version), raw_version
    except ValueError as exc:
        logger.warning("%s", exc)
        return None


def _java_bins_in(home: Path) -> Iterator[Path]:
    """从可能的 Java 安装目录中找出 java 可执行文件。"""
    java_name = _java_bin_name()

    direct = home / "bin" / java_name
    if direct.is_file():
        yield direct

    # macOS 的 JVM 目录结构为 <jdk>/Contents/Home/bin/java
    if platform.system() == "Darwin":
        mac_home = home / "Contents" / "Home" / "bin" / java_name
        if mac_home.is_file():
            yield mac_home


def _windows_registry_java_homes() -> Iterator[Path]:
    """从 Windows 注册表读取已安装 JDK 的 JavaHome。"""
    if platform.system() != "Windows":
        return

    try:
        import winreg
    except ImportError:  # pragma: no cover - 非 Windows 环境
        return

    locations = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\JavaSoft\JDK"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\JavaSoft\Java Development Kit"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Eclipse Adoptium\JDK"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\JavaSoft\JDK"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\JavaSoft\Java Development Kit"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Eclipse Adoptium\JDK"),
    ]

    for hive, subkey in locations:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                index = 0
                while True:
                    try:
                        name = winreg.EnumKey(key, index)
                    except OSError:
                        break
                    index += 1
                    try:
                        with winreg.OpenKey(key, name) as version_key:
                            java_home, _ = winreg.QueryValueEx(version_key, "JavaHome")
                    except OSError:
                        continue
                    if java_home:
                        yield Path(java_home)
        except OSError:
            continue


def _iter_java_binaries() -> Iterator[Path]:
    """按平台枚举所有可能的 java 可执行文件。"""
    system = platform.system()

    # 环境变量
    for variable in ("JAVA_HOME", "JDK_HOME"):
        value = os.environ.get(variable)
        if value:
            yield from _java_bins_in(Path(value).expanduser())

    # PATH 中的 java
    which_java = shutil.which("java")
    if which_java:
        yield Path(which_java)

    roots: List[Path] = []

    if system == "Windows":
        for env_name in ("ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(env_name)
            if base:
                roots.append(Path(base) / "Java")
                roots.append(Path(base) / "Eclipse Adoptium")
        for java_home in _windows_registry_java_homes():
            yield from _java_bins_in(java_home)
    elif system == "Darwin":
        roots.append(Path("/Library/Java/JavaVirtualMachines"))
        roots.append(Path.home() / "Library" / "Java" / "JavaVirtualMachines")
    elif system == "Linux":
        roots.append(Path("/usr/lib/jvm"))
        roots.append(Path.home() / ".jdks")
    else:
        logger.warning(
            "当前系统 %s 没有预设的 JDK 扫描目录, 仅扫描 JAVA_HOME/PATH", system
        )

    # 启动器自己下载的 JDK
    roots.append(get_jdk_dir())

    for root in roots:
        if not root.is_dir():
            continue
        try:
            children = sorted(root.iterdir(), key=lambda item: item.name.lower())
        except OSError as exc:
            logger.warning("无法读取目录 %s: %s", root, exc)
            continue
        for child in children:
            if child.is_dir():
                yield from _java_bins_in(child)


def scan_java_installations() -> List[JavaInstallation]:
    """扫描本机所有可用的 Java, 并解析其主版本号。"""
    system = platform.system()
    logger.info("开始扫描 Java 环境 (系统: %s, 架构: %s)", system, platform.machine())

    installations: List[JavaInstallation] = []
    seen = set()

    for java_bin in _iter_java_binaries():
        try:
            resolved = java_bin.resolve()
        except OSError:
            resolved = java_bin

        key = os.path.normcase(str(resolved))
        if key in seen:
            continue
        seen.add(key)

        version_info = _query_java_version(java_bin)
        if version_info is None:
            continue

        version, raw_version = version_info
        installation = JavaInstallation(
            path=resolved,
            version=version,
            raw_version=raw_version,
        )
        installations.append(installation)
        logger.info("发现 Java %d (%s): %s", version, raw_version, resolved)

    logger.info("Java 扫描完成, 共发现 %d 个可用环境", len(installations))
    return installations


# ---------------------------------------------------------------------------
# 自动下载与安装
# ---------------------------------------------------------------------------

def _adoptium_arch() -> str:
    """根据 platform.machine() 返回 Adoptium 使用的架构标识。"""
    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        return "aarch64"
    # Intel / AMD 及其他常见 64 位架构
    return "x64"


def _download_file(url: str, destination: Path) -> None:
    """从 url 下载文件到 destination。"""
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "DragonMC-Launcher/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response, open(
            destination, "wb"
        ) as file_obj:
            shutil.copyfileobj(response, file_obj, length=1024 * 1024)
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError(f"下载 Java 失败: {exc}") from exc

    size = destination.stat().st_size
    if size == 0:
        raise RuntimeError("下载的 Java 压缩包为空")
    logger.info("下载完成: %s (%.1f MB)", destination.name, size / 1024 / 1024)


def _is_within(base: Path, target: Path) -> bool:
    """target (解析后) 是否位于 base 之内。"""
    try:
        Path(target).resolve().relative_to(Path(base).resolve())
        return True
    except ValueError:
        return False


def _validate_member_path(destination: Path, member_name: str) -> None:
    """防止压缩包路径穿越 (如 ../../etc/passwd)。"""
    base = destination.resolve()
    target = (destination / member_name).resolve()
    if not _is_within(base, target):
        raise RuntimeError(f"Java 压缩包包含非法路径: {member_name!r}")


def _extract_archive(archive: Path, destination: Path) -> None:
    """根据文件内容自动识别 zip / tar.gz 并解压。

    对每个成员的 name 与 (软/硬) 链接目标 linkname 都做路径穿越校验,
    并使用 ``filter="tar"`` 解压 (Python < 3.12 回退到无 filter)。
    """
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as zip_file:
            for member in zip_file.infolist():
                _validate_member_path(destination, member.filename)
            zip_file.extractall(destination)
        return

    try:
        with tarfile.open(archive, "r:*") as tar_file:
            base = destination.resolve()
            for member in tar_file.getmembers():
                _validate_member_path(destination, member.name)
                # 软链接的 linkname 相对于链接所在目录; 硬链接相对于压缩包根目录
                if member.issym():
                    link_base = (destination / member.name).parent
                    link_target = (link_base / member.linkname).resolve()
                elif member.islnk():
                    link_target = (destination / member.linkname).resolve()
                else:
                    link_target = None
                if link_target is not None and not _is_within(base, link_target):
                    raise RuntimeError(
                        f"Java 压缩包含非法链接: {member.name!r}"
                    )
                try:
                    tar_file.extract(member, destination, filter="tar")
                except TypeError:  # Python < 3.12 不支持 filter 参数
                    tar_file.extract(member, destination)
    except (tarfile.TarError, RuntimeError) as exc:
        raise RuntimeError(f"无法解压 Java 压缩包: {exc}") from exc


def _find_java_home(root: Path) -> Optional[Path]:
    """在解压目录中定位包含 bin/java 的 JDK 根目录。"""
    if not root.is_dir():
        return None

    java_name = _java_bin_name()
    javac_name = "javac.exe" if platform.system() == "Windows" else "javac"
    candidates: List[Path] = []

    for dirpath, _dirnames, filenames in os.walk(root):
        bin_dir = Path(dirpath)
        if bin_dir.name == "bin" and java_name in filenames:
            candidates.append(bin_dir.parent)

    if not candidates:
        return None

    # 优先选择同时包含 javac 的 JDK, 并选择层级最浅的目录
    candidates.sort(
        key=lambda home: (
            not (home / "bin" / javac_name).is_file(),
            len(home.parts),
        )
    )
    return candidates[0]


def _java_bin_in_home(home: Path) -> Optional[Path]:
    """在 Java 根目录中返回 java 可执行文件路径。"""
    found_home = _find_java_home(home)
    if found_home is None:
        return None
    java_bin = found_home / "bin" / _java_bin_name()
    return java_bin if java_bin.is_file() else None


def _configure_permissions(java_bin: Path, java_home: Path) -> None:
    """为 Unix 系统的 java 授予可执行权限, 并处理 macOS 隔离属性。"""
    system = platform.system()
    if system == "Windows":
        return

    try:
        os.chmod(java_bin, 0o755)
        logger.info("已为 %s 设置可执行权限 (755)", java_bin)
    except OSError as exc:
        logger.warning("设置可执行权限失败: %s", exc)

    if system == "Darwin":
        try:
            subprocess.run(
                ["xattr", "-d", "com.apple.quarantine", "-r", str(java_home)],
                check=False,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            logger.info("已清除 macOS Gatekeeper 隔离属性: %s", java_home)
        except FileNotFoundError:
            logger.warning("未找到 xattr 命令, 跳过 Gatekeeper 隔离属性清理")


def _fetch_adoptium_checksum(major_version: int) -> Optional[str]:
    """从 Adoptium assets API 查询指定主版本 JDK 压缩包的 sha256 校验和。

    网络失败或解析异常时返回 None 并记录告警; 调用方必须拒绝继续安装,
    不能在缺少校验和的情况下使用远端压缩包。
    """
    system = platform.system()
    os_name = _ADOPTIUM_OS.get(system)
    if os_name is None:
        return None
    arch = _adoptium_arch()
    api_url = (
        "https://api.adoptium.net/v3/assets/feature_releases/"
        f"{major_version}/ga"
        f"?architecture={arch}&heap_size=normal&image_type=jdk"
        f"&jvm_impl=hotspot&os={os_name}&vendor=eclipse"
    )
    try:
        request = urllib.request.Request(
            api_url, headers={"User-Agent": "DragonMC-Launcher/1.0"}
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            payload = response.read().decode("utf-8", errors="replace")
        data = json.loads(payload)
    except (urllib.error.URLError, OSError, json.JSONDecodeError, ValueError) as exc:
        logger.warning(
            "获取 Java %d 校验和失败, 跳过完整性校验: %s", major_version, exc
        )
        return None

    if not isinstance(data, list) or not data:
        return None
    try:
        for release in data:
            for binary in release.get("binaries") or []:
                package = binary.get("package") or {}
                checksum = package.get("checksum")
                if checksum:
                    return str(checksum).strip().lower()
    except (AttributeError, KeyError, IndexError, TypeError):
        return None
    return None


def install_java(major_version: int) -> Path:
    """确保指定主版本的 Java 已安装, 返回 java 可执行文件路径。

    如果托管目录中没有该版本, 则从 Adoptium 下载并解压到
    ``<DragonMC 数据目录>/jdk/temurin-<major>/``。
    """
    if major_version <= 0:
        raise ValueError(f"非法的 Java 主版本号: {major_version}")

    jdk_dir = get_jdk_dir()
    jdk_dir.mkdir(parents=True, exist_ok=True)
    target_home = jdk_dir / f"temurin-{major_version}"

    existing_bin = _java_bin_in_home(target_home)
    if existing_bin is not None:
        version_info = _query_java_version(existing_bin)
        if version_info is not None and version_info[0] == major_version:
            logger.info("Java %d 已存在: %s", major_version, existing_bin)
            return existing_bin
        logger.warning("目录 %s 中的 Java 版本不匹配, 将重新安装", target_home)

    system = platform.system()
    os_name = _ADOPTIUM_OS.get(system)
    if os_name is None:
        raise RuntimeError(f"不支持的系统: {system}")

    arch = _adoptium_arch()
    url = ADOPTIUM_BINARY_URL.format(
        version=major_version,
        os=os_name,
        arch=arch,
    )
    extension = ".zip" if system == "Windows" else ".tar.gz"

    logger.info(
        "开始下载 Java %d (%s/%s): %s", major_version, os_name, arch, url
    )

    with tempfile.TemporaryDirectory(prefix=".download-", dir=str(jdk_dir)) as temp_dir:
        temp_path = Path(temp_dir)
        archive_path = temp_path / f"temurin-{major_version}{extension}"

        _download_file(url, archive_path)

        expected_sha256 = _fetch_adoptium_checksum(major_version)
        if expected_sha256 is None:
            raise RuntimeError("无法获取 Java 压缩包 sha256 校验和, 拒绝继续安装")
        actual = hashlib.sha256(archive_path.read_bytes()).hexdigest()
        if actual != expected_sha256:
            raise RuntimeError(
                f"Java 压缩包校验和不匹配: 期望 {expected_sha256}, 实际 {actual}"
            )
        logger.info("Java 压缩包 sha256 校验通过")

        extract_dir = temp_path / "extract"
        extract_dir.mkdir()
        logger.info("正在解压 %s", archive_path.name)
        _extract_archive(archive_path, extract_dir)

        source_home = _find_java_home(extract_dir)
        if source_home is None:
            raise RuntimeError("解压后的压缩包中未找到 bin/java, 安装失败")

        if target_home.exists():
            shutil.rmtree(target_home)
        shutil.move(str(source_home), str(target_home))

    java_bin = _java_bin_in_home(target_home)
    if java_bin is None:
        raise RuntimeError(f"安装完成后未找到 Java 可执行文件: {target_home}")

    _configure_permissions(java_bin, target_home)

    version_info = _query_java_version(java_bin)
    if version_info is None:
        logger.warning("Java %d 已安装, 但无法解析其版本: %s", major_version, java_bin)
    elif version_info[0] != major_version:
        logger.warning(
            "期望 Java %d, 实际为 Java %d (%s)",
            major_version,
            version_info[0],
            version_info[1],
        )
    else:
        logger.info("Java %d 安装完成: %s", major_version, java_bin)

    return java_bin


# ---------------------------------------------------------------------------
# 对外主入口
# ---------------------------------------------------------------------------

def get_java_for_mc(
    mc_version: str,
    auto_install: bool = True,
) -> Optional[Path]:
    """根据 Minecraft 版本返回最合适的 java 可执行文件路径。

    Args:
        mc_version: Minecraft 版本号, 如 ``"1.20.4"``。
        auto_install: 本地缺少匹配版本时是否自动下载安装。

    Returns:
        java 可执行文件路径; 无法找到且未安装成功时返回 ``None``。
    """
    majors = required_java_majors(mc_version)
    logger.info("Minecraft %s 需要 Java 主版本 %s", mc_version, majors)

    installations = scan_java_installations()
    by_major: dict = {}
    for installation in installations:
        by_major.setdefault(installation.version, []).append(installation)

    for major in majors:
        matches = by_major.get(major)
        if matches:
            chosen = matches[0]
            logger.info(
                "为 Minecraft %s 选择 Java %d: %s",
                mc_version,
                major,
                chosen.path,
            )
            return chosen.path

    if not auto_install:
        logger.warning(
            "未找到 Minecraft %s 所需的 Java %s, 且已禁用自动下载",
            mc_version,
            majors,
        )
        return None

    for major in majors:
        try:
            logger.info("本地缺少 Java %d, 开始自动下载安装", major)
            return install_java(major)
        except (RuntimeError, OSError):
            logger.exception("自动安装 Java %d 失败", major)

    return None


# ---------------------------------------------------------------------------
# 测试入口
# ---------------------------------------------------------------------------

def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    args = sys.argv[1:]
    auto_install = "--install" in args
    versions = [arg for arg in args if not arg.startswith("-")]
    if not versions:
        versions = ["1.16.5", "1.18.1", "1.20.4", "1.21"]

    print(f"平台: {platform.system()} {platform.machine()}")
    print(f"数据目录: {get_data_dir()}")
    print(f"JDK 目录: {get_jdk_dir()}")
    print()

    installations = scan_java_installations()
    if installations:
        print("已检测到的 Java:")
        for installation in installations:
            print(f"  - {installation}")
    else:
        print("未检测到可用的 Java 环境。")
    print()

    print(f"Minecraft 版本匹配 (自动下载: {'开启' if auto_install else '关闭'}):")
    for mc_version in versions:
        try:
            majors = required_java_majors(mc_version)
        except ValueError as exc:
            print(f"  - {mc_version}: {exc}")
            continue

        java_path = get_java_for_mc(mc_version, auto_install=auto_install)
        result = str(java_path) if java_path else "未找到匹配的 Java"
        print(f"  - Minecraft {mc_version}: 需要 Java {majors} -> {result}")

    if not auto_install:
        print("\n提示: 追加 --install 参数可在缺失时自动从 Adoptium 下载。")


if __name__ == "__main__":
    main()
