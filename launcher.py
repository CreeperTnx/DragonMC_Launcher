"""DragonMC Launcher 游戏启动编排模块。

职责:
1. 获取 Minecraft 版本清单与指定版本的 version.json;
2. 下载启动所需文件: 客户端 jar、libraries、assets、日志配置;
3. 解析 libraries 的规则 (OS / 特性) 与 native 分类, 构建 classpath;
4. 拼装 JVM 参数与游戏参数 (支持 ${...} 变量替换);
5. 借助 java_manager 选择正确的 Java, 以子进程方式启动游戏并管理生命周期。

所有网络与进程操作均通过可替换的函数执行, 便于单元测试隔离。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import subprocess
import threading
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import downloader
import java_manager

logger = logging.getLogger(__name__)

# Mojang 官方地址 (可替换为镜像)
VERSION_MANIFEST_URL = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
RESOURCES_BASE = "https://resources.download.minecraft.net/"
LIBRARIES_BASE = "https://libraries.minecraft.net/"

# 默认 JVM 参数
DEFAULT_JVM_ARGS: Tuple[str, ...] = ("-Xmx2G",)

__all__ = [
    "LaunchConfig",
    "Launcher",
    "GameProcess",
    "LauncherError",
    "offline_uuid",
    "parse_library_name",
    "library_artifact_path",
    "library_allowed_on_os",
    "resolve_native_classifier",
    "mc_os_name",
]


class LauncherError(RuntimeError):
    """启动流程中的错误。"""


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def mc_os_name() -> str:
    """返回 Minecraft 使用的操作系统标识 (windows / osx / linux)。"""
    system = platform.system()
    if system == "Windows":
        return "windows"
    if system == "Darwin":
        return "osx"
    if system == "Linux":
        return "linux"
    return system.lower()


def offline_uuid(player_name: str) -> str:
    """根据玩家名生成离线模式 UUID (与官方 OfflinePlayer 算法一致)。"""
    digest = hashlib.md5(f"OfflinePlayer:{player_name}".encode("utf-8")).digest()
    data = bytearray(digest)
    data[6] = (data[6] & 0x0F) | 0x30  # version 3
    data[8] = (data[8] & 0x3F) | 0x80  # IETF variant
    return str(uuid.UUID(bytes=bytes(data)))


# ---------------------------------------------------------------------------
# 库坐标解析与规则判断
# ---------------------------------------------------------------------------

def parse_library_name(name: str) -> Tuple[str, str, str, Optional[str]]:
    """解析 Maven 坐标 ``group:artifact:version[:classifier]``。

    Returns:
        (group, artifact, version, classifier)
    """
    parts = name.split(":")
    if len(parts) < 3:
        raise ValueError(f"非法的库坐标: {name!r}")
    group, artifact, version = parts[0], parts[1], parts[2]
    classifier = parts[3] if len(parts) > 3 and parts[3] else None
    return group, artifact, version, classifier


def library_artifact_path(name: str, classifier: Optional[str] = None) -> str:
    """返回库在 Maven 仓库布局中的相对路径。"""
    group, artifact, version, name_classifier = parse_library_name(name)
    classifier = classifier or name_classifier
    group_path = group.replace(".", "/")
    file_name = f"{artifact}-{version}"
    if classifier:
        file_name += f"-{classifier}"
    file_name += ".jar"
    return f"{group_path}/{artifact}/{version}/{file_name}"


def library_allowed_on_os(rules: Optional[Sequence[Dict[str, Any]]], os_name: str) -> bool:
    """根据 libraries 的 rules 判断当前系统是否应加载该库。"""
    if not rules:
        return True

    allowed = False
    for rule in rules:
        action = rule.get("action", "allow")
        rule_os = (rule.get("os") or {}).get("name")
        if rule_os is None or rule_os == os_name:
            allowed = action == "allow"
    return allowed


def resolve_native_classifier(
    library: Dict[str, Any], os_name: str
) -> Optional[str]:
    """解析库的 native 分类器 (例如 natives-windows)。"""
    natives = library.get("natives") or {}
    if not isinstance(natives, dict):
        return None
    raw = natives.get(os_name)
    if not raw:
        return None
    return raw


# ---------------------------------------------------------------------------
# 启动配置
# ---------------------------------------------------------------------------

@dataclass
class LaunchConfig:
    """一次启动所需的全部配置。"""

    game_dir: Path
    version_id: str
    player_name: str = "Player"

    java_path: Optional[Path] = None          # None 时由 java_manager 自动选择
    jvm_args: Optional[List[str]] = None      # 为 None 时使用默认 JVM 参数
    extra_jvm_args: List[str] = field(default_factory=list)
    extra_game_args: List[str] = field(default_factory=list)

    assets_dir: Optional[Path] = None
    libraries_dir: Optional[Path] = None
    versions_dir: Optional[Path] = None
    natives_dir: Optional[Path] = None

    resolution: Optional[Tuple[int, int]] = None
    fullscreen: bool = False
    demo: bool = False

    auth_uuid: Optional[str] = None
    auth_access_token: str = "0"
    user_type: str = "msa"

    auto_download: bool = True

    @property
    def uuid(self) -> str:
        return self.auth_uuid or offline_uuid(self.player_name)

    def derived_dirs(self) -> Dict[str, Path]:
        """解析最终使用的各目录 (未指定时落在 game_dir 下)。"""
        game_dir = Path(self.game_dir)
        return {
            "assets": Path(self.assets_dir) if self.assets_dir else game_dir / "assets",
            "libraries": (
                Path(self.libraries_dir)
                if self.libraries_dir
                else game_dir / "libraries"
            ),
            "versions": (
                Path(self.versions_dir)
                if self.versions_dir
                else game_dir / "versions"
            ),
            "natives": (
                Path(self.natives_dir)
                if self.natives_dir
                else game_dir / "versions" / self.version_id / "natives"
            ),
        }


# ---------------------------------------------------------------------------
# 启动器
# ---------------------------------------------------------------------------

class Launcher:
    """Minecraft 启动编排器。"""

    def __init__(self, config: LaunchConfig):
        self.config = config
        self._dirs = config.derived_dirs()
        self._version_dir = self._dirs["versions"] / config.version_id

        self._manifest: Optional[Dict[str, Any]] = None
        self._version_json: Optional[Dict[str, Any]] = None
        self._logging_config_path: Optional[Path] = None

    # ---- 元数据 ----

    def get_version_manifest(self, refresh: bool = False) -> Dict[str, Any]:
        if self._manifest is None or refresh:
            logger.info("获取版本清单: %s", VERSION_MANIFEST_URL)
            self._manifest = downloader.fetch_json(VERSION_MANIFEST_URL)
        return self._manifest

    def get_version_json(self, refresh: bool = False) -> Dict[str, Any]:
        if self._version_json is not None and not refresh:
            return self._version_json

        self._version_dir.mkdir(parents=True, exist_ok=True)

        manifest = self.get_version_manifest()
        versions = manifest.get("versions") or []
        entry = None
        for item in versions:
            if item.get("id") == self.config.version_id:
                entry = item
                break
        if entry is None:
            raise LauncherError(f"版本清单中找不到版本: {self.config.version_id}")

        url = entry.get("url")
        if not url:
            raise LauncherError(f"版本 {self.config.version_id} 缺少下载地址")

        # 版本 JSON 落盘并用清单自带的 sha1 校验, 防止远端/中间人篡改版本元数据
        expected_sha1 = entry.get("sha1")
        if (
            not isinstance(expected_sha1, str)
            or len(expected_sha1) != 40
            or not downloader.is_hex_digest(expected_sha1)
        ):
            raise LauncherError("版本清单缺少有效的版本 JSON sha1 校验值")
        version_file = self._version_dir / f"{self.config.version_id}.json"
        logger.info("获取版本 JSON: %s", url)
        try:
            downloader.download_file(url, version_file, sha1=expected_sha1)
        except downloader.DownloadError as exc:
            raise LauncherError(f"下载或校验版本 JSON 失败: {exc}") from exc

        try:
            data = json.loads(version_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise LauncherError(f"无法解析版本 JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise LauncherError("版本 JSON 格式非法: 期望对象")
        self._version_json = data
        return data

    # ---- Java ----

    def get_java_path(self) -> Path:
        if self.config.java_path is not None:
            return Path(self.config.java_path)
        java_path = java_manager.get_java_for_mc(
            self.config.version_id, auto_install=self.config.auto_download
        )
        if java_path is None:
            raise LauncherError(
                f"未找到 Minecraft {self.config.version_id} 所需的 Java 环境"
            )
        return java_path

    # ---- 下载准备 ----

    def prepare(self) -> None:
        """确保启动所需的文件全部就绪 (已存在且校验通过的会被跳过)。"""
        version_json = self.get_version_json()

        self._download_client(version_json)
        self._download_libraries(version_json)
        self._extract_natives(version_json)
        self._download_logging_config(version_json)
        self._download_assets(version_json)

    def _download_client(self, version_json: Dict[str, Any]) -> None:
        downloads = version_json.get("downloads") or {}
        client = downloads.get("client") or {}
        url = client.get("url")
        if not url:
            raise LauncherError("版本 JSON 缺少客户端下载地址")

        destination = self._version_dir / f"{self.config.version_id}.jar"
        downloader.download_file(
            url,
            destination,
            sha1=client.get("sha1"),
            size=client.get("size"),
        )

    def _library_downloads(
        self, library: Dict[str, Any], os_name: str
    ) -> List[Dict[str, Any]]:
        """返回一个库需要下载的条目 (artifact / native classifier)。"""
        results: List[Dict[str, Any]] = []
        downloads = library.get("downloads")
        has_downloads = isinstance(downloads, dict) and bool(downloads)

        artifact = downloads.get("artifact") if has_downloads else None
        if artifact is None and "downloads" not in library:
            # 没有 downloads 时退化为 Maven 仓库布局
            path = library_artifact_path(library["name"])
            artifact = {"path": path, "url": LIBRARIES_BASE + path}

        if artifact is not None:
            results.append(
                {
                    "path": artifact["path"],
                    "url": artifact["url"],
                    "sha1": artifact.get("sha1"),
                    "size": artifact.get("size"),
                    "is_native": False,
                }
            )

        classifier = resolve_native_classifier(library, os_name)
        if classifier:
            classifiers = (downloads.get("classifiers") or {}) if isinstance(
                downloads, dict
            ) else {}
            native_artifact = classifiers.get(classifier)
            if native_artifact is None:
                native_artifact = {
                    "path": library_artifact_path(library["name"], classifier),
                    "url": LIBRARIES_BASE
                    + library_artifact_path(library["name"], classifier),
                }
            results.append(
                {
                    "path": native_artifact["path"],
                    "url": native_artifact["url"],
                    "sha1": native_artifact.get("sha1"),
                    "size": native_artifact.get("size"),
                    "is_native": True,
                }
            )

        return results

    def _collect_library_tasks(
        self, version_json: Dict[str, Any]
    ) -> Tuple[List[downloader.DownloadTask], List[Path], List[Dict[str, Any]]]:
        """收集 libraries 下载任务, 同时返回 (classpath 条目, native 信息)。"""
        os_name = mc_os_name()
        tasks: List[downloader.DownloadTask] = []
        classpath: List[Path] = []
        native_entries: List[Dict[str, Any]] = []

        for library in version_json.get("libraries") or []:
            rules = library.get("rules")
            if not library_allowed_on_os(rules, os_name):
                continue

            for entry in self._library_downloads(library, os_name):
                destination = self._dirs["libraries"] / entry["path"]
                tasks.append(
                    downloader.DownloadTask(
                        url=entry["url"],
                        destination=destination,
                        sha1=entry.get("sha1"),
                        size=entry.get("size"),
                    )
                )
                if entry["is_native"]:
                    native_entries.append(
                        {"destination": destination, "extract": library.get("extract")}
                    )
                else:
                    classpath.append(destination)

        return tasks, classpath, native_entries

    def _download_libraries(self, version_json: Dict[str, Any]) -> List[Path]:
        tasks, classpath, _natives = self._collect_library_tasks(version_json)
        if tasks:
            results = downloader.download_many(tasks)
            failed = [r for r in results if not r.ok]
            if failed:
                first = failed[0]
                raise LauncherError(
                    f"下载库失败: {first.task.url} ({first.error})"
                )
        return classpath

    def _extract_natives(self, version_json: Dict[str, Any]) -> None:
        _tasks, _classpath, native_entries = self._collect_library_tasks(version_json)
        if not native_entries:
            return

        natives_dir = self._dirs["natives"]
        natives_dir.mkdir(parents=True, exist_ok=True)

        for entry in native_entries:
            jar_path = Path(entry["destination"])
            if not jar_path.is_file():
                continue
            excludes = (entry.get("extract") or {}).get("exclude") or []
            try:
                with zipfile.ZipFile(jar_path) as archive:
                    for member in archive.infolist():
                        if any(
                            member.filename.startswith(ex) for ex in excludes
                        ):
                            continue
                        if member.filename.endswith("/"):
                            continue
                        try:
                            downloader.validate_within(
                                natives_dir, natives_dir / member.filename
                            )
                        except downloader.DownloadError as exc:
                            logger.warning(
                                "natives 压缩包含非法路径, 已跳过 %s: %s",
                                member.filename,
                                exc,
                            )
                            continue
                        archive.extract(member, natives_dir)
            except (zipfile.BadZipFile, OSError) as exc:
                logger.warning("解压 natives 失败 %s: %s", jar_path, exc)

    def _download_logging_config(self, version_json: Dict[str, Any]) -> None:
        logging_cfg = (version_json.get("logging") or {}).get("client") or {}
        file_info = logging_cfg.get("file") or {}
        url = file_info.get("url")
        if not url:
            self._logging_config_path = None
            return
        try:
            log_id = downloader.safe_component(file_info.get("id") or "log4j2.xml")
        except downloader.DownloadError as exc:
            raise LauncherError(f"日志配置文件名非法: {exc}") from exc
        destination = self._version_dir / log_id
        downloader.validate_within(self._version_dir, destination)
        downloader.download_file(
            url, destination, sha1=file_info.get("sha1")
        )
        self._logging_config_path = destination

    def _download_assets(self, version_json: Dict[str, Any]) -> None:
        asset_index_info = version_json.get("assetIndex") or {}
        index_id = asset_index_info.get("id")
        index_url = asset_index_info.get("url")
        if not index_id or not index_url:
            logger.warning("版本缺少 assetIndex, 跳过资源下载")
            return
        try:
            index_id = downloader.safe_component(index_id)
        except downloader.DownloadError as exc:
            raise LauncherError(f"assetIndex id 非法: {exc}") from exc

        indexes_dir = self._dirs["assets"] / "indexes"
        indexes_dir.mkdir(parents=True, exist_ok=True)
        index_path = indexes_dir / f"{index_id}.json"
        downloader.download_file(
            index_url, index_path,
            sha1=asset_index_info.get("sha1"),
            size=asset_index_info.get("size"),
        )

        try:
            index_data = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise LauncherError(f"无法读取资源索引 {index_path}: {exc}") from exc

        objects = index_data.get("objects") or {}
        if not objects:
            return

        tasks: List[downloader.DownloadTask] = []
        for asset_hash, meta in objects.items():
            if not isinstance(meta, dict):
                continue
            if not downloader.is_hex_digest(asset_hash):
                logger.warning("跳过非法 asset hash: %r", asset_hash)
                continue
            prefix = asset_hash[:2]
            destination = self._dirs["assets"] / "objects" / prefix / asset_hash
            tasks.append(
                downloader.DownloadTask(
                    url=f"{RESOURCES_BASE}{prefix}/{asset_hash}",
                    destination=destination,
                    sha1=meta.get("hash") or asset_hash,
                    size=meta.get("size"),
                )
            )

        if tasks:
            results = downloader.download_many(tasks)
            failed = [r for r in results if not r.ok]
            if failed:
                first = failed[0]
                raise LauncherError(
                    f"下载资源失败: {first.task.url} ({first.error})"
                )

    # ---- 参数构建 ----

    def _substitution_variables(self) -> Dict[str, str]:
        assets_dir = self._dirs["assets"]
        game_dir = Path(self.config.game_dir)
        return {
            "auth_player_name": self.config.player_name,
            "version_name": self.config.version_id,
            "game_directory": str(game_dir),
            "assets_root": str(assets_dir),
            "assets_index_name": (
                self._version_json.get("assetIndex", {}).get("id")
                if self._version_json
                else ""
            ) or "",
            "auth_uuid": self.config.uuid,
            "auth_access_token": self.config.auth_access_token,
            "user_type": self.config.user_type,
            "version_type": (
                self._version_json.get("type") if self._version_json else "release"
            ) or "release",
            "user_properties": "{}",
            "resolution_width": (
                str(self.config.resolution[0]) if self.config.resolution else "854"
            ),
            "resolution_height": (
                str(self.config.resolution[1]) if self.config.resolution else "480"
            ),
            "natives_directory": str(self._dirs["natives"]),
            "launcher_name": "DragonMC",
            "launcher_version": "1.0",
            "clientid": "",
            "auth_xuid": "",
        }

    @staticmethod
    def _substitute(text: str, variables: Dict[str, str]) -> str:
        def repl(match: "re.Match[str]") -> str:
            return variables.get(match.group(1), match.group(0))

        return re.sub(r"\$\{([^}]+)\}", repl, text)

    def _features(self) -> Dict[str, bool]:
        return {
            "is_demo_user": self.config.demo,
            "has_custom_resolution": self.config.resolution is not None,
            "has_quick_plays_support": False,
            "is_quick_play_singleplayer": False,
            "is_quick_play_multiplayer": False,
            "is_quick_play_realms": False,
        }

    def _evaluate_rules(
        self,
        rules: Optional[Sequence[Dict[str, Any]]],
        features: Dict[str, bool],
        os_name: str,
    ) -> bool:
        if not rules:
            return True
        allowed = False
        for rule in rules:
            if not _rule_matches(rule, features, os_name):
                continue
            allowed = rule.get("action", "allow") == "allow"
        return allowed

    def _parse_argument_list(
        self, arg_list: Sequence[Any], variables: Dict[str, str]
    ) -> List[str]:
        features = self._features()
        os_name = mc_os_name()
        result: List[str] = []
        for item in arg_list:
            if isinstance(item, str):
                result.append(self._substitute(item, variables))
            elif isinstance(item, dict):
                rules = item.get("rules")
                if not self._evaluate_rules(rules, features, os_name):
                    continue
                value = item.get("value")
                values = value if isinstance(value, list) else [value]
                for value_item in values:
                    if value_item is None:
                        continue
                    result.append(self._substitute(str(value_item), variables))
        return result

    def build_jvm_args(self) -> List[str]:
        if self.config.jvm_args is not None:
            args = list(self.config.jvm_args)
        else:
            args = list(DEFAULT_JVM_ARGS)
        args.extend(self.config.extra_jvm_args)
        args.append(f"-Djava.library.path={self._dirs['natives']}")
        if self._logging_config_path is not None and self._logging_config_path.is_file():
            args.append(
                f"-Dlog4j2.configurationFile=file://{self._logging_config_path}"
            )
        return args

    def build_classpath(self) -> str:
        version_json = self.get_version_json()
        _tasks, classpath, _natives = self._collect_library_tasks(version_json)
        client_jar = self._version_dir / f"{self.config.version_id}.jar"
        entries = [str(path) for path in classpath] + [str(client_jar)]
        return os.pathsep.join(entries)

    def build_game_args(self) -> List[str]:
        version_json = self.get_version_json()
        variables = self._substitution_variables()

        arguments = version_json.get("arguments")
        if isinstance(arguments, dict) and "game" in arguments:
            args = self._parse_argument_list(arguments["game"], variables)
        else:
            legacy = version_json.get("minecraftArguments")
            if not legacy:
                raise LauncherError("版本 JSON 缺少游戏参数 (arguments/minecraftArguments)")
            args = [self._substitute(tok, variables) for tok in legacy.split()]

        args.extend(self.config.extra_game_args)

        if self.config.resolution is not None:
            width, height = self.config.resolution
            args.extend(["--width", str(width), "--height", str(height)])
        if self.config.fullscreen:
            args.append("--fullscreen")

        return args

    def build_command(self) -> List[str]:
        version_json = self.get_version_json()
        main_class = version_json.get("mainClass")
        if not main_class:
            raise LauncherError("版本 JSON 缺少 mainClass")

        java = str(self.get_java_path())
        command = [java]
        command.extend(self.build_jvm_args())
        command.extend(["-cp", self.build_classpath()])
        command.append(main_class)
        command.extend(self.build_game_args())
        return command

    # ---- 启动 ----

    def launch(self, *, prepare: bool = True) -> GameProcess:
        """启动游戏, 返回 GameProcess 句柄。"""
        if prepare:
            self.prepare()
        command = self.build_command()
        logger.info("启动 Minecraft: %s", " ".join(command))
        return GameProcess.launch(command, cwd=Path(self.config.game_dir))


def _rule_matches(
    rule: Dict[str, Any], features: Dict[str, bool], os_name: str
) -> bool:
    """判断一条 rule 是否命中 (os / features 全部满足)。"""
    rule_os = rule.get("os")
    if isinstance(rule_os, dict):
        name = rule_os.get("name")
        if name is not None and name != os_name:
            return False

    rule_features = rule.get("features")
    if isinstance(rule_features, dict):
        for key, expected in rule_features.items():
            if bool(features.get(key)) != bool(expected):
                return False
    return True


# ---------------------------------------------------------------------------
# 子进程生命周期
# ---------------------------------------------------------------------------

class GameProcess:
    """运行中的游戏进程句柄, 负责非阻塞地转发输出与优雅停止。"""

    def __init__(self, process: subprocess.Popen, on_output: Optional[Any] = None):
        self._process = process
        self._on_output = on_output
        self._returncode: Optional[int] = None
        self._reader_threads: List[threading.Thread] = []

        if process.stdout is not None:
            self._reader_threads.append(
                self._start_reader(process.stdout, "stdout")
            )
        if process.stderr is not None:
            self._reader_threads.append(
                self._start_reader(process.stderr, "stderr")
            )

    # ---- 构造 ----

    @classmethod
    def launch(
        cls,
        command: Sequence[str],
        *,
        cwd: Optional[Path] = None,
        env: Optional[Dict[str, str]] = None,
        on_output: Optional[Any] = None,
    ) -> "GameProcess":
        process = subprocess.Popen(
            list(command),
            cwd=str(cwd) if cwd else None,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        return cls(process, on_output=on_output)

    def _start_reader(self, stream: Any, name: str) -> threading.Thread:
        def reader() -> None:
            try:
                for line in iter(stream.readline, ""):
                    if not line:
                        break
                    line = line.rstrip("\n")
                    logger.info("[game:%s] %s", name, line)
                    if self._on_output is not None:
                        try:
                            self._on_output(line, name)
                        except Exception:
                            logger.exception("游戏输出回调执行失败")
            except (ValueError, OSError):
                pass

        thread = threading.Thread(
            target=reader, name=f"game-{name}-reader", daemon=True
        )
        thread.start()
        return thread

    # ---- 查询与控制 ----

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def returncode(self) -> Optional[int]:
        if self._returncode is None:
            self._returncode = self._process.poll()
        return self._returncode

    def is_alive(self) -> bool:
        return self._process.poll() is None

    def wait(self, timeout: Optional[float] = None) -> int:
        try:
            code = self._process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            raise
        self._returncode = code
        return code

    def stop(self, grace_seconds: float = 5.0) -> Optional[int]:
        """请求进程结束, 超时后强制杀死, 返回最终退出码 (若可获取)。"""
        if self._process.poll() is not None:
            self._returncode = self._process.returncode
            return self._returncode

        try:
            self._process.terminate()
        except OSError:
            pass

        try:
            code = self._process.wait(timeout=grace_seconds)
            self._returncode = code
            return code
        except subprocess.TimeoutExpired:
            logger.warning("游戏未在 %.1f 秒内退出, 强制杀死", grace_seconds)
            try:
                self._process.kill()
            except OSError:
                pass
            try:
                self._returncode = self._process.wait(timeout=grace_seconds)
            except (subprocess.TimeoutExpired, OSError):
                self._returncode = None
            return self._returncode


# ---------------------------------------------------------------------------
# 测试 / 演示入口
# ---------------------------------------------------------------------------

def main() -> None:
    import logging as _logging

    _logging.basicConfig(
        level=_logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    import sys

    if len(sys.argv) < 3:
        print("用法: python launcher.py <游戏目录> <MC 版本> [玩家名]")
        return

    game_dir = Path(sys.argv[1])
    version_id = sys.argv[2]
    player_name = sys.argv[3] if len(sys.argv) > 3 else "Player"

    config = LaunchConfig(
        game_dir=game_dir,
        version_id=version_id,
        player_name=player_name,
    )
    launcher = Launcher(config)

    print("将要使用的启动命令:")
    print("  " + " \\\n  ".join(launcher.build_command()))
    print("\n确认后调用 launcher.launch() 启动游戏 (演示模式不会实际启动)。")


if __name__ == "__main__":
    main()
