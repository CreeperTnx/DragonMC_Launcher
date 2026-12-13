"""java_manager.py 的单元测试。

运行方式:
    python3 -m pytest test_java_manager.py -v
"""

import io
import logging
import platform
import sys
import tarfile
import types
import urllib.error
import zipfile
from pathlib import Path
from unittest import mock

import pytest

import java_manager as jm


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------

def _write_tar(path: Path, entries: dict) -> None:
    """entries: {归档内路径: (内容 bytes, 权限)}"""
    with tarfile.open(path, "w:gz") as archive:
        for name, (data, mode) in entries.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            archive.addfile(info, io.BytesIO(data))


def _write_zip(path: Path, entries: dict) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        for name, (data, _mode) in entries.items():
            archive.writestr(name, data)


def _fake_download(entries: dict, received: list):
    """返回一个替代 _download_file 的函数, 记录 URL 并写出模拟压缩包。"""

    def download(url: str, destination: Path) -> None:
        destination = Path(destination)
        received.append((url, destination))
        if destination.name.endswith(".zip"):
            _write_zip(destination, entries)
        else:
            _write_tar(destination, entries)

    return download


def _matching_checksum(received: list):
    """在安装流程下载模拟包后, 返回与该包实际内容匹配的 sha256。"""

    def checksum(major: int) -> str:
        archive = Path(received[-1][1])
        return jm.hashlib.sha256(archive.read_bytes()).hexdigest()

    return checksum


def _installation(tmp_path: Path, major: int) -> jm.JavaInstallation:
    return jm.JavaInstallation(
        path=tmp_path / f"java-{major}" / "bin" / "java",
        version=major,
        raw_version=f"{major}.0.1",
    )


# ---------------------------------------------------------------------------
# 版本解析
# ---------------------------------------------------------------------------

class TestVersionParsing:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("1.8.0_392", 8),
            ("1.8.0", 8),
            ("16.0.2", 16),
            ("17", 17),
            ("17-ea", 17),
            ("21.0.1+12", 21),
        ],
    )
    def test_parse_major_version(self, raw, expected):
        assert jm._parse_major_version(raw) == expected

    def test_parse_major_version_invalid(self):
        with pytest.raises(ValueError):
            jm._parse_major_version("openjdk")

    @pytest.mark.parametrize(
        ("mc_version", "expected"),
        [
            ("1.20.4", (1, 20, 4)),
            ("1.20", (1, 20, 0)),
            ("v1.21.1", (1, 21, 1)),
            (" 1.7.10 ", (1, 7, 10)),
        ],
    )
    def test_parse_mc_version(self, mc_version, expected):
        assert jm._parse_mc_version(mc_version) == expected

    def test_parse_mc_version_invalid(self):
        with pytest.raises(ValueError, match="无法解析 Minecraft 版本号"):
            jm._parse_mc_version("23w45a")


class TestRequiredJavaMajors:
    @pytest.mark.parametrize(
        ("mc_version", "expected"),
        [
            ("1.7.10", [8]),
            ("1.12.2", [8]),
            ("1.16.5", [8]),
            ("1.17", [16, 17]),
            ("1.17.1", [16, 17]),
            ("1.18", [17, 16]),
            ("1.18.1", [17, 16]),
            ("1.18.2", [17]),
            ("1.19.4", [17]),
            ("1.20.4", [17]),
            ("1.20.5", [21]),
            ("1.21", [21]),
            ("1.21.4", [21]),
        ],
    )
    def test_boundaries(self, mc_version, expected):
        assert jm.required_java_majors(mc_version) == expected

    def test_invalid_version(self):
        with pytest.raises(ValueError):
            jm.required_java_majors("snapshot")


# ---------------------------------------------------------------------------
# 数据目录与架构
# ---------------------------------------------------------------------------

class TestDataDirAndArch:
    def test_env_override(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DRAGONMC_HOME", str(tmp_path / "custom"))
        monkeypatch.delenv("DRAGONMC_DATA_DIR", raising=False)
        assert jm.get_data_dir() == tmp_path / "custom"
        assert jm.get_jdk_dir() == tmp_path / "custom" / "jdk"

    def test_data_dir_env_override(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DRAGONMC_HOME", raising=False)
        monkeypatch.setenv("DRAGONMC_DATA_DIR", str(tmp_path / "data-dir"))
        assert jm.get_data_dir() == tmp_path / "data-dir"

    def test_windows_data_dir(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DRAGONMC_HOME", raising=False)
        monkeypatch.delenv("DRAGONMC_DATA_DIR", raising=False)
        monkeypatch.setattr(jm.platform, "system", lambda: "Windows")
        monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
        assert jm.get_data_dir() == tmp_path / "appdata" / "DragonMC"

        monkeypatch.delenv("APPDATA")
        monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
        assert jm.get_data_dir() == tmp_path / "home" / "AppData" / "Roaming" / "DragonMC"

    def test_macos_data_dir(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DRAGONMC_HOME", raising=False)
        monkeypatch.delenv("DRAGONMC_DATA_DIR", raising=False)
        monkeypatch.setattr(jm.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
        assert (
            jm.get_data_dir()
            == tmp_path / "home" / "Library" / "Application Support" / "DragonMC"
        )

    def test_linux_data_dir(self, monkeypatch, tmp_path):
        monkeypatch.delenv("DRAGONMC_HOME", raising=False)
        monkeypatch.delenv("DRAGONMC_DATA_DIR", raising=False)
        monkeypatch.setattr(jm.platform, "system", lambda: "Linux")
        monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
        assert jm.get_data_dir() == tmp_path / "xdg" / "DragonMC"

        monkeypatch.delenv("XDG_DATA_HOME")
        monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
        assert jm.get_data_dir() == tmp_path / "home" / ".local" / "share" / "DragonMC"

    @pytest.mark.parametrize(
        ("machine", "expected"),
        [
            ("arm64", "aarch64"),
            ("aarch64", "aarch64"),
            ("x86_64", "x64"),
            ("AMD64", "x64"),
        ],
    )
    def test_adoptium_arch(self, monkeypatch, machine, expected):
        monkeypatch.setattr(jm.platform, "machine", lambda: machine)
        assert jm._adoptium_arch() == expected


# ---------------------------------------------------------------------------
# java -version 解析与扫描
# ---------------------------------------------------------------------------

class TestScanning:
    def test_query_java_version_from_stderr(self, monkeypatch):
        completed = mock.Mock(
            stdout="",
            stderr='openjdk version "17.0.1" 2023-10-17\nOpenJDK Runtime Environment',
        )
        monkeypatch.setattr(jm.subprocess, "run", lambda *args, **kwargs: completed)

        assert jm._query_java_version(Path("/fake/java")) == (17, "17.0.1")

    def test_query_java_version_unrecognized_output(self, monkeypatch):
        completed = mock.Mock(stdout="", stderr="something unexpected")
        monkeypatch.setattr(jm.subprocess, "run", lambda *args, **kwargs: completed)

        assert jm._query_java_version(Path("/fake/java")) is None

    def test_query_java_version_subprocess_error(self, caplog):
        with mock.patch.object(jm.subprocess, "run", side_effect=OSError("boom")):
            assert jm._query_java_version(Path("/fake/java")) is None
        assert "失败" in caplog.text

    @pytest.mark.skipif(platform.system() == "Windows", reason="需要 POSIX shell")
    def test_query_java_version_real_process(self, tmp_path):
        script = tmp_path / "java"
        script.write_text(
            "#!/bin/sh\n"
            'echo \'openjdk version "1.8.0_392" 2024-01-01\' >&2\n',
            encoding="utf-8",
        )
        script.chmod(0o755)

        assert jm._query_java_version(script) == (8, "1.8.0_392")

    def test_java_bins_in_direct_home(self, tmp_path):
        java_name = jm._java_bin_name()
        java_bin = tmp_path / "bin" / java_name
        java_bin.parent.mkdir()
        java_bin.write_text("")

        assert list(jm._java_bins_in(tmp_path)) == [java_bin]

    def test_java_bins_in_macos_home(self, monkeypatch, tmp_path):
        monkeypatch.setattr(jm.platform, "system", lambda: "Darwin")
        java_bin = tmp_path / "Contents" / "Home" / "bin" / "java"
        java_bin.parent.mkdir(parents=True)
        java_bin.write_text("")

        assert list(jm._java_bins_in(tmp_path)) == [java_bin]

    def test_scan_deduplicates_and_skips_invalid(self, monkeypatch, tmp_path, caplog):
        caplog.set_level(logging.INFO, logger="java_manager")

        valid = tmp_path / "jdk17" / "bin" / "java"
        valid.parent.mkdir(parents=True)
        valid.write_text("")

        broken = tmp_path / "broken" / "bin" / "java"
        broken.parent.mkdir(parents=True)
        broken.write_text("")

        monkeypatch.setattr(
            jm,
            "_iter_java_binaries",
            lambda: iter([valid, broken, valid]),
        )
        monkeypatch.setattr(
            jm,
            "_query_java_version",
            lambda path: (17, "17.0.1") if Path(path) == valid else None,
        )

        installations = jm.scan_java_installations()

        assert len(installations) == 1
        assert installations[0].version == 17
        assert installations[0].path == valid.resolve()
        assert "发现 Java 17" in caplog.text
        assert "共发现 1 个" in caplog.text

    def test_windows_registry_java_homes(self, monkeypatch):
        monkeypatch.setattr(jm.platform, "system", lambda: "Windows")

        class FakeKey:
            def __init__(self, name, values=None, children=None):
                self.name = name
                self.values = values or {}
                self.children = children or {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        root = FakeKey(
            "JDK",
            children={
                "17.0.1": FakeKey("17.0.1", values={"JavaHome": r"C:\Java\jdk-17"}),
                "11.0.2": FakeKey("11.0.2", values={"JavaHome": r"C:\Java\jdk-11"}),
            },
        )

        fake_winreg = types.ModuleType("winreg")
        fake_winreg.HKEY_LOCAL_MACHINE = 1
        roots = {r"SOFTWARE\JavaSoft\JDK": root}

        def open_key(handle, path):
            if isinstance(handle, FakeKey):
                if path in handle.children:
                    return handle.children[path]
                raise OSError("missing subkey")
            if path in roots:
                return roots[path]
            raise OSError("missing key")

        def enum_key(key, index):
            names = list(key.children)
            if index >= len(names):
                raise OSError("no more")
            return names[index]

        def query_value(key, name):
            if name in key.values:
                return key.values[name], 1
            raise OSError("missing value")

        fake_winreg.OpenKey = open_key
        fake_winreg.EnumKey = enum_key
        fake_winreg.QueryValueEx = query_value
        monkeypatch.setitem(sys.modules, "winreg", fake_winreg)

        homes = list(jm._windows_registry_java_homes())

        assert homes == [Path(r"C:\Java\jdk-17"), Path(r"C:\Java\jdk-11")]

    def test_windows_registry_skipped_on_other_platforms(self, monkeypatch):
        monkeypatch.setattr(jm.platform, "system", lambda: "Linux")
        assert list(jm._windows_registry_java_homes()) == []


# ---------------------------------------------------------------------------
# 压缩包、定位与权限
# ---------------------------------------------------------------------------

class TestArchiveAndPermissions:
    def test_extract_zip(self, tmp_path):
        archive = tmp_path / "jdk.zip"
        _write_zip(archive, {"jdk/bin/java": (b"x", 0o644)})
        destination = tmp_path / "out"
        destination.mkdir()

        jm._extract_archive(archive, destination)

        assert (destination / "jdk" / "bin" / "java").read_bytes() == b"x"

    def test_extract_tar_gz(self, tmp_path):
        archive = tmp_path / "jdk.tar.gz"
        _write_tar(archive, {"jdk/bin/java": (b"x", 0o755)})
        destination = tmp_path / "out"
        destination.mkdir()

        jm._extract_archive(archive, destination)

        assert (destination / "jdk" / "bin" / "java").read_bytes() == b"x"

    @pytest.mark.parametrize("suffix", [".zip", ".tar.gz"])
    def test_extract_rejects_path_traversal(self, tmp_path, suffix):
        archive = tmp_path / f"evil{suffix}"
        if suffix == ".zip":
            _write_zip(archive, {"../../evil.txt": (b"x", 0o644)})
        else:
            _write_tar(archive, {"../../evil.txt": (b"x", 0o644)})

        with pytest.raises(RuntimeError, match="非法路径"):
            jm._extract_archive(archive, tmp_path / "out")

    def test_extract_tar_rejects_symlink_escape(self, tmp_path):
        archive = tmp_path / "evil-link.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            data = b"x"
            info = tarfile.TarInfo("jdk/bin/java")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
            link = tarfile.TarInfo("jdk/bin/escape")
            link.type = tarfile.SYMTYPE
            link.linkname = "../../../../outside"
            tar.addfile(link)

        with pytest.raises(RuntimeError, match="非法链接"):
            jm._extract_archive(archive, tmp_path / "out")

    def test_extract_tar_allows_internal_relative_symlink(self, tmp_path):
        archive = tmp_path / "jdk-link.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            data = b"license"
            info = tarfile.TarInfo("jdk/legal/java.base/LICENSE")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
            link = tarfile.TarInfo("jdk/legal/jdk.jlink/LICENSE")
            link.type = tarfile.SYMTYPE
            link.linkname = "../java.base/LICENSE"
            tar.addfile(link)

        destination = tmp_path / "out"
        jm._extract_archive(archive, destination)

        extracted = destination / "jdk/legal/jdk.jlink/LICENSE"
        assert extracted.is_symlink()
        assert extracted.resolve() == (
            destination / "jdk/legal/java.base/LICENSE"
        ).resolve()

    @pytest.mark.parametrize(
        ("member", "valid"),
        [
            ("jdk-17/bin/java", True),
            ("jdk-17/Contents/Home/bin/java", True),
            ("../outside", False),
            ("/etc/passwd", False),
        ],
    )
    def test_validate_member_path(self, tmp_path, member, valid):
        if valid:
            jm._validate_member_path(tmp_path, member)
        else:
            with pytest.raises(RuntimeError):
                jm._validate_member_path(tmp_path, member)

    def test_find_java_home_prefers_real_jdk(self, tmp_path):
        java_name = jm._java_bin_name()
        javac_name = "javac.exe" if platform.system() == "Windows" else "javac"

        jdk_bin = tmp_path / "jdk-17" / "bin"
        jdk_bin.mkdir(parents=True)
        (jdk_bin / java_name).write_text("")
        (jdk_bin / javac_name).write_text("")

        jre_bin = tmp_path / "jdk-17" / "jre" / "bin"
        jre_bin.mkdir(parents=True)
        (jre_bin / java_name).write_text("")

        assert jm._find_java_home(tmp_path) == tmp_path / "jdk-17"

    def test_find_java_home_returns_none(self, tmp_path):
        assert jm._find_java_home(tmp_path) is None
        assert jm._find_java_home(tmp_path / "missing") is None

    def test_java_bin_in_home(self, tmp_path):
        java_name = jm._java_bin_name()
        direct = tmp_path / "bin" / java_name
        direct.parent.mkdir()
        direct.write_text("")

        assert jm._java_bin_in_home(tmp_path) == direct

    def test_java_bin_in_home_nested(self, tmp_path):
        java_name = jm._java_bin_name()
        nested = tmp_path / "jdk-17" / "bin" / java_name
        nested.parent.mkdir(parents=True)
        nested.write_text("")

        assert jm._java_bin_in_home(tmp_path) == nested

    def test_java_bin_in_home_returns_none(self, tmp_path):
        assert jm._java_bin_in_home(tmp_path) is None

    def test_permissions_linux(self, monkeypatch, tmp_path):
        monkeypatch.setattr(jm.platform, "system", lambda: "Linux")
        chmod_calls = []
        monkeypatch.setattr(
            jm.os, "chmod", lambda path, mode: chmod_calls.append((Path(path), mode))
        )

        java_bin = tmp_path / "bin" / "java"
        jm._configure_permissions(java_bin, tmp_path)

        assert chmod_calls == [(java_bin, 0o755)]

    def test_permissions_windows(self, monkeypatch, tmp_path):
        monkeypatch.setattr(jm.platform, "system", lambda: "Windows")
        chmod = mock.Mock()
        run = mock.Mock()
        monkeypatch.setattr(jm.os, "chmod", chmod)
        monkeypatch.setattr(jm.subprocess, "run", run)

        jm._configure_permissions(tmp_path / "bin" / "java.exe", tmp_path)

        chmod.assert_not_called()
        run.assert_not_called()

    def test_permissions_macos_clears_quarantine(self, monkeypatch, tmp_path):
        monkeypatch.setattr(jm.platform, "system", lambda: "Darwin")
        chmod = mock.Mock()
        run = mock.Mock()
        monkeypatch.setattr(jm.os, "chmod", chmod)
        monkeypatch.setattr(jm.subprocess, "run", run)

        java_bin = tmp_path / "bin" / "java"
        jm._configure_permissions(java_bin, tmp_path)

        chmod.assert_called_once_with(java_bin, 0o755)
        run.assert_called_once()
        args, kwargs = run.call_args
        assert args[0] == [
            "xattr",
            "-d",
            "com.apple.quarantine",
            "-r",
            str(tmp_path),
        ]
        assert kwargs["check"] is False


# ---------------------------------------------------------------------------
# 下载
# ---------------------------------------------------------------------------

class TestDownload:
    def test_download_file(self, monkeypatch, tmp_path):
        requests = []

        def fake_urlopen(request, timeout=None):
            requests.append((request, timeout))
            return io.BytesIO(b"payload")

        monkeypatch.setattr(jm.urllib.request, "urlopen", fake_urlopen)
        destination = tmp_path / "jdk.tar.gz"

        jm._download_file("https://example.com/jdk.tar.gz", destination)

        assert destination.read_bytes() == b"payload"
        request, timeout = requests[0]
        assert request.full_url == "https://example.com/jdk.tar.gz"
        assert request.get_header("User-agent") == "DragonMC-Launcher/1.0"
        assert timeout == 60

    def test_download_file_network_error(self, monkeypatch, tmp_path):
        def fake_urlopen(request, timeout=None):
            raise urllib.error.URLError("offline")

        monkeypatch.setattr(jm.urllib.request, "urlopen", fake_urlopen)

        with pytest.raises(RuntimeError, match="下载 Java 失败"):
            jm._download_file("https://example.com/jdk", tmp_path / "jdk")

    def test_download_file_empty_response(self, monkeypatch, tmp_path):
        monkeypatch.setattr(
            jm.urllib.request,
            "urlopen",
            lambda request, timeout=None: io.BytesIO(b""),
        )

        with pytest.raises(RuntimeError, match="为空"):
            jm._download_file("https://example.com/jdk", tmp_path / "jdk")

    def test_fetch_adoptium_checksum(self, monkeypatch):
        monkeypatch.setattr(jm.platform, "system", lambda: "Linux")
        monkeypatch.setattr(jm.platform, "machine", lambda: "x86_64")
        payload = jm.json.dumps(
            [{"binaries": [{"package": {"checksum": "ABCD1234"}}]}]
        ).encode()
        monkeypatch.setattr(
            jm.urllib.request,
            "urlopen",
            lambda request, timeout=None: io.BytesIO(payload),
        )

        assert jm._fetch_adoptium_checksum(17) == "abcd1234"

    def test_fetch_adoptium_checksum_network_error(self, monkeypatch):
        monkeypatch.setattr(jm.platform, "system", lambda: "Linux")
        monkeypatch.setattr(jm.platform, "machine", lambda: "x86_64")
        monkeypatch.setattr(
            jm.urllib.request,
            "urlopen",
            mock.Mock(side_effect=urllib.error.URLError("offline")),
        )

        assert jm._fetch_adoptium_checksum(17) is None


# ---------------------------------------------------------------------------
# 安装
# ---------------------------------------------------------------------------

class TestInstallJava:
    def test_rejects_invalid_major(self):
        with pytest.raises(ValueError):
            jm.install_java(0)

    def test_unsupported_platform(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DRAGONMC_HOME", str(tmp_path))
        monkeypatch.setattr(jm.platform, "system", lambda: "Plan9")
        monkeypatch.setattr(jm.platform, "machine", lambda: "x86_64")

        with pytest.raises(RuntimeError, match="不支持的系统"):
            jm.install_java(17)

    def test_linux_install_downloads_and_extracts(self, monkeypatch, tmp_path, caplog):
        caplog.set_level(logging.INFO, logger="java_manager")
        monkeypatch.setenv("DRAGONMC_HOME", str(tmp_path / "data"))
        monkeypatch.setattr(jm.platform, "system", lambda: "Linux")
        monkeypatch.setattr(jm.platform, "machine", lambda: "x86_64")
        monkeypatch.setattr(jm, "_query_java_version", lambda path: (17, "17.0.1"))

        entries = {
            "jdk-17.0.1+12/bin/java": (b"#!/bin/sh\n", 0o755),
            "jdk-17.0.1+12/bin/javac": (b"", 0o755),
        }
        received = []
        monkeypatch.setattr(jm, "_download_file", _fake_download(entries, received))
        monkeypatch.setattr(jm, "_fetch_adoptium_checksum", _matching_checksum(received))

        java_bin = jm.install_java(17)

        expected_dir = tmp_path / "data" / "jdk" / "temurin-17"
        assert java_bin == expected_dir / "bin" / "java"
        assert java_bin.read_bytes() == b"#!/bin/sh\n"

        url, archive = received[0]
        assert url == jm.ADOPTIUM_BINARY_URL.format(
            version=17, os="linux", arch="x64"
        )
        assert archive.name.endswith(".tar.gz")
        assert "开始下载 Java 17" in caplog.text
        assert "Java 17 安装完成" in caplog.text

    def test_windows_install_uses_zip(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DRAGONMC_HOME", str(tmp_path / "data"))
        monkeypatch.setattr(jm.platform, "system", lambda: "Windows")
        monkeypatch.setattr(jm.platform, "machine", lambda: "AMD64")
        monkeypatch.setattr(jm, "_query_java_version", lambda path: (17, "17.0.1"))

        entries = {
            "jdk-17.0.1+12/bin/java.exe": (b"exe", 0o755),
            "jdk-17.0.1+12/bin/javac.exe": (b"", 0o755),
        }
        received = []
        monkeypatch.setattr(jm, "_download_file", _fake_download(entries, received))
        monkeypatch.setattr(jm, "_fetch_adoptium_checksum", _matching_checksum(received))

        java_bin = jm.install_java(17)

        expected_dir = tmp_path / "data" / "jdk" / "temurin-17"
        assert java_bin == expected_dir / "bin" / "java.exe"
        url, archive = received[0]
        assert url == jm.ADOPTIUM_BINARY_URL.format(
            version=17, os="windows", arch="x64"
        )
        assert archive.name.endswith(".zip")

    def test_macos_install_uses_arm64_and_clears_quarantine(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("DRAGONMC_HOME", str(tmp_path / "data"))
        monkeypatch.setattr(jm.platform, "system", lambda: "Darwin")
        monkeypatch.setattr(jm.platform, "machine", lambda: "arm64")
        monkeypatch.setattr(jm, "_query_java_version", lambda path: (17, "17.0.1"))

        entries = {
            "jdk-17.0.1+12/Contents/Home/bin/java": (b"mac", 0o755),
            "jdk-17.0.1+12/Contents/Home/bin/javac": (b"", 0o755),
        }
        received = []
        monkeypatch.setattr(jm, "_download_file", _fake_download(entries, received))
        monkeypatch.setattr(jm, "_fetch_adoptium_checksum", _matching_checksum(received))

        with mock.patch.object(jm.subprocess, "run") as run:
            java_bin = jm.install_java(17)

        expected_dir = tmp_path / "data" / "jdk" / "temurin-17"
        assert java_bin == expected_dir / "bin" / "java"
        assert java_bin.read_bytes() == b"mac"

        url, _archive = received[0]
        assert url == jm.ADOPTIUM_BINARY_URL.format(
            version=17, os="mac", arch="aarch64"
        )
        run.assert_called_once()
        assert run.call_args.args[0][:4] == [
            "xattr",
            "-d",
            "com.apple.quarantine",
            "-r",
        ]

    def test_reuses_existing_matching_installation(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DRAGONMC_HOME", str(tmp_path))
        monkeypatch.setattr(jm.platform, "system", lambda: "Linux")
        monkeypatch.setattr(jm, "_query_java_version", lambda path: (17, "17.0.1"))
        monkeypatch.setattr(
            jm,
            "_download_file",
            lambda *args: pytest.fail("已存在匹配版本时不应重新下载"),
        )

        existing = tmp_path / "jdk" / "temurin-17" / "bin" / "java"
        existing.parent.mkdir(parents=True)
        existing.write_text("")

        assert jm.install_java(17) == existing

    def test_reinstalls_when_existing_version_mismatches(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DRAGONMC_HOME", str(tmp_path))
        monkeypatch.setattr(jm.platform, "system", lambda: "Linux")
        monkeypatch.setattr(jm.platform, "machine", lambda: "x86_64")

        versions = iter([(8, "1.8.0_392"), (17, "17.0.1")])
        monkeypatch.setattr(jm, "_query_java_version", lambda path: next(versions))

        existing = tmp_path / "jdk" / "temurin-17" / "bin" / "java"
        existing.parent.mkdir(parents=True)
        existing.write_text("stale")

        entries = {
            "jdk-17.0.1+12/bin/java": (b"new", 0o755),
            "jdk-17.0.1+12/bin/javac": (b"", 0o755),
        }
        received = []
        monkeypatch.setattr(jm, "_download_file", _fake_download(entries, received))
        monkeypatch.setattr(jm, "_fetch_adoptium_checksum", _matching_checksum(received))

        java_bin = jm.install_java(17)

        assert len(received) == 1
        assert java_bin.read_bytes() == b"new"

    def test_rejects_checksum_mismatch(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DRAGONMC_HOME", str(tmp_path / "data"))
        monkeypatch.setattr(jm.platform, "system", lambda: "Linux")
        monkeypatch.setattr(jm.platform, "machine", lambda: "x86_64")
        entries = {"jdk-17/bin/java": (b"tampered", 0o755)}
        received = []
        monkeypatch.setattr(jm, "_download_file", _fake_download(entries, received))
        monkeypatch.setattr(
            jm, "_fetch_adoptium_checksum", lambda major: "0" * 64
        )

        with pytest.raises(RuntimeError, match="校验和不匹配"):
            jm.install_java(17)
        assert not (tmp_path / "data" / "jdk" / "temurin-17").exists()

    def test_rejects_missing_checksum(self, monkeypatch, tmp_path):
        monkeypatch.setenv("DRAGONMC_HOME", str(tmp_path / "data"))
        monkeypatch.setattr(jm.platform, "system", lambda: "Linux")
        monkeypatch.setattr(jm.platform, "machine", lambda: "x86_64")
        entries = {"jdk-17/bin/java": (b"unknown", 0o755)}
        received = []
        monkeypatch.setattr(jm, "_download_file", _fake_download(entries, received))
        monkeypatch.setattr(jm, "_fetch_adoptium_checksum", lambda major: None)

        with pytest.raises(RuntimeError, match="无法获取.*校验和"):
            jm.install_java(17)
        assert not (tmp_path / "data" / "jdk" / "temurin-17").exists()


# ---------------------------------------------------------------------------
# 版本选择
# ---------------------------------------------------------------------------

class TestGetJavaForMc:
    def test_selects_matching_local_java(self, monkeypatch, tmp_path):
        java16 = _installation(tmp_path, 16)
        java17 = _installation(tmp_path, 17)
        monkeypatch.setattr(
            jm, "scan_java_installations", lambda: [java17, java16]
        )

        assert jm.get_java_for_mc("1.17.1", auto_install=False) == java16.path
        assert jm.get_java_for_mc("1.18.1", auto_install=False) == java17.path
        assert jm.get_java_for_mc("1.20.4", auto_install=False) == java17.path

    def test_requires_exact_java8(self, monkeypatch, tmp_path):
        monkeypatch.setattr(
            jm, "scan_java_installations", lambda: [_installation(tmp_path, 17)]
        )
        monkeypatch.setattr(
            jm,
            "install_java",
            lambda major: pytest.fail("auto_install=False 时不应安装"),
        )

        assert jm.get_java_for_mc("1.16.5", auto_install=False) is None

    def test_returns_none_when_missing_without_auto_install(
        self, monkeypatch, caplog
    ):
        caplog.set_level(logging.WARNING, logger="java_manager")
        monkeypatch.setattr(jm, "scan_java_installations", lambda: [])

        assert jm.get_java_for_mc("1.21", auto_install=False) is None
        assert "已禁用自动下载" in caplog.text

    def test_auto_installs_missing_version(self, monkeypatch):
        monkeypatch.setattr(jm, "scan_java_installations", lambda: [])
        calls = []

        def fake_install(major):
            calls.append(major)
            return Path(f"/managed/java-{major}/bin/java")

        monkeypatch.setattr(jm, "install_java", fake_install)

        assert jm.get_java_for_mc("1.21") == Path("/managed/java-21/bin/java")
        assert calls == [21]

    def test_auto_install_prefers_java16_for_1_17(self, monkeypatch):
        monkeypatch.setattr(jm, "scan_java_installations", lambda: [])
        calls = []

        def fake_install(major):
            calls.append(major)
            return Path(f"/managed/java-{major}/bin/java")

        monkeypatch.setattr(jm, "install_java", fake_install)

        assert jm.get_java_for_mc("1.17.1") == Path("/managed/java-16/bin/java")
        assert calls == [16]

    def test_auto_install_falls_back_to_next_major(self, monkeypatch, caplog):
        caplog.set_level(logging.ERROR, logger="java_manager")
        monkeypatch.setattr(jm, "scan_java_installations", lambda: [])
        attempts = []

        def fake_install(major):
            attempts.append(major)
            if major == 16:
                raise RuntimeError("download failed")
            return Path("/managed/java-17/bin/java")

        monkeypatch.setattr(jm, "install_java", fake_install)

        assert jm.get_java_for_mc("1.17.1") == Path("/managed/java-17/bin/java")
        assert attempts == [16, 17]
        assert "自动安装 Java 16 失败" in caplog.text
