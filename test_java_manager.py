"""src/java_manager.py 的验证测试。

所有网络与子进程均被 mock 隔离, 对结果做硬断言。
运行:
    cd /workspace && python3 -m pytest test_java_manager.py -q
"""

from __future__ import annotations

import io
import os
import subprocess
import sys
import tarfile
import types
import zipfile
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
import java_manager as jm  # noqa: E402


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def _fake_java_version_run(stderr: str, stdout: str = "", returncode: int = 0):
    def _run(cmd, **kwargs):
        return types.SimpleNamespace(
            stderr=stderr, stdout=stdout, returncode=returncode
        )
    return _run


def _make_java(tmp_path: Path, home_name: str) -> Path:
    home = tmp_path / home_name
    (home / "bin").mkdir(parents=True)
    bin_path = home / "bin" / "java"
    bin_path.write_text("#!/bin/sh\n")
    return bin_path


# ---------------------------------------------------------------------------
# 版本解析
# ---------------------------------------------------------------------------

class TestVersionParsing:
    @pytest.mark.parametrize(
        ("output", "expected"),
        [
            ('openjdk version "1.8.0_382"', ("1.8.0_382", 8)),
            ('openjdk version "17.0.9" 2023-10-17', ("17.0.9", 17)),
            ('openjdk version "21.0.1" 2023-10-17', ("21.0.1", 21)),
            ('openjdk version "11.0.2" 2020-01-14', ("11.0.2", 11)),
            ('java version "1.8.0_202"', ("1.8.0_202", 8)),
        ],
    )
    def test_parse_java_version(self, output, expected):
        assert jm.parse_java_version(output) == expected

    def test_parse_java_version_invalid(self):
        assert jm.parse_java_version("not a version") is None
        assert jm.parse_java_version("") is None

    @pytest.mark.parametrize(
        ("output", "major"),
        [
            ('java version "1.8.0_202"', 8),
            ('openjdk version "17.0.9"', 17),
            ('openjdk version "21"', 21),
        ],
    )
    def test_parse_java_major(self, output, major):
        assert jm.parse_java_major(output) == major

    def test_read_java_version_uses_stderr(self, tmp_path):
        java = _make_java(tmp_path, "jdk8")
        with mock.patch.object(
            jm.subprocess, "run",
            side_effect=_fake_java_version_run('java version "1.8.0_382"\n'),
        ):
            assert jm.read_java_version(java) == ("1.8.0_382", 8)

    def test_read_java_version_uses_stdout_fallback(self, tmp_path):
        java = _make_java(tmp_path, "jdk17")
        with mock.patch.object(
            jm.subprocess, "run",
            side_effect=_fake_java_version_run("", 'openjdk version "17.0.9"\n'),
        ):
            assert jm.read_java_version(java) == ("17.0.9", 17)

    def test_read_java_version_handles_oserror(self, tmp_path):
        java = _make_java(tmp_path, "jdkbad")
        with mock.patch.object(
            jm.subprocess, "run", side_effect=OSError("no exec")
        ):
            assert jm.read_java_version(java) is None


# ---------------------------------------------------------------------------
# 数据目录
# ---------------------------------------------------------------------------

class TestDataDir:
    def test_linux(self):
        with mock.patch.object(jm.platform, "system", return_value="Linux"), \
                mock.patch.object(Path, "home", return_value=Path("/home/u")):
            assert jm.get_data_dir() == Path("/home/u/.local/share/DragonMC")

    def test_macos(self):
        with mock.patch.object(jm.platform, "system", return_value="Darwin"), \
                mock.patch.object(Path, "home", return_value=Path("/Users/u")):
            assert jm.get_data_dir() == (
                Path("/Users/u/Library/Application Support/DragonMC")
            )

    def test_windows_uses_appdata(self):
        with mock.patch.object(jm.platform, "system", return_value="Windows"), \
                mock.patch.dict(os.environ, {"APPDATA": r"C:\Users\u\AppData\Roaming"}):
            assert jm.get_data_dir() == Path(r"C:\Users\u\AppData\Roaming") / "DragonMC"

    def test_jdk_dir_is_under_data_dir(self):
        with mock.patch.object(jm.platform, "system", return_value="Linux"), \
                mock.patch.object(Path, "home", return_value=Path("/home/u")):
            assert jm.get_jdk_dir() == (
                Path("/home/u/.local/share/DragonMC/jdk")
            )


# ---------------------------------------------------------------------------
# MC 版本匹配
# ---------------------------------------------------------------------------

class TestMcMatching:
    @pytest.mark.parametrize(
        ("mc", "majors"),
        [
            ("1.12.2", [8]),
            ("1.16.5", [8]),
            ("1.17", [17, 16]),
            ("1.18.1", [17, 16]),
            ("1.18.2", [17]),
            ("1.20.1", [17]),
            ("1.20.4", [17]),
            ("1.20.5", [21]),
            ("1.21", [21]),
        ],
    )
    def test_required_java_majors(self, mc, majors):
        assert jm.required_java_majors(mc) == majors

    def test_required_java_majors_invalid(self):
        with pytest.raises(ValueError):
            jm.required_java_majors("snapshot-xyz")

    def test_boundary_1_16_5_vs_1_17(self):
        assert jm.required_java_majors("1.16.5") == [8]
        assert jm.required_java_majors("1.17") == [17, 16]

    def test_boundary_1_20_4_vs_1_20_5(self):
        assert jm.required_java_majors("1.20.4") == [17]
        assert jm.required_java_majors("1.20.5") == [21]


# ---------------------------------------------------------------------------
# 本地扫描
# ---------------------------------------------------------------------------

class TestScanning:
    def test_scan_finds_all_versions(self, tmp_path):
        _make_java(tmp_path, "jdk8")
        _make_java(tmp_path, "jdk17")

        def run(cmd, **kwargs):
            if "jdk8" in cmd[0]:
                return types.SimpleNamespace(
                    stderr='java version "1.8.0_382"\n', stdout="", returncode=0
                )
            return types.SimpleNamespace(
                stderr='openjdk version "17.0.9"\n', stdout="", returncode=0
            )

        with mock.patch.object(jm, "_jdk_scan_roots", return_value=[tmp_path]), \
                mock.patch.object(jm.subprocess, "run", side_effect=run):
            installs = jm.scan_java_installations()

        majors = sorted(i.major for i in installs)
        assert majors == [8, 17]
        assert all(i.path.name == "java" for i in installs)

    def test_scan_ignores_java_outside_bin(self, tmp_path):
        stray = tmp_path / "notbin" / "java"
        (tmp_path / "notbin").mkdir()
        stray.write_text("x")
        with mock.patch.object(jm, "_jdk_scan_roots", return_value=[tmp_path]), \
                mock.patch.object(jm.subprocess, "run") as run_mock:
            installs = jm.scan_java_installations()
        assert installs == []
        run_mock.assert_not_called()

    def test_scan_skips_unparseable(self, tmp_path):
        _make_java(tmp_path, "broken")
        with mock.patch.object(jm, "_jdk_scan_roots", return_value=[tmp_path]), \
                mock.patch.object(
                    jm.subprocess, "run",
                    side_effect=_fake_java_version_run("garbage\n"),
                ):
            assert jm.scan_java_installations() == []

    def test_scan_roots_include_managed_and_platform(self):
        with mock.patch.object(jm.platform, "system", return_value="Linux"), \
                mock.patch.object(jm, "get_jdk_dir", return_value=Path("/d/jdk")):
            roots = jm._jdk_scan_roots()
        assert Path("/usr/lib/jvm") in roots
        assert Path("/d/jdk") in roots

    def test_scan_roots_windows(self):
        with mock.patch.object(jm.platform, "system", return_value="Windows"), \
                mock.patch.object(jm, "get_jdk_dir", return_value=Path("/d/jdk")):
            roots = jm._jdk_scan_roots()
        assert Path(r"C:\Program Files\Java") in roots
        assert Path(r"C:\Program Files\Eclipse Adoptium") in roots

    def test_scan_roots_macos(self):
        with mock.patch.object(jm.platform, "system", return_value="Darwin"), \
                mock.patch.object(jm, "get_jdk_dir", return_value=Path("/d/jdk")):
            roots = jm._jdk_scan_roots()
        assert Path("/Library/Java/JavaVirtualMachines") in roots


# ---------------------------------------------------------------------------
# get_java_for_mc
# ---------------------------------------------------------------------------

class TestGetJavaForMc:
    def test_local_hit(self):
        install = jm.JavaInstallation(
            path=Path("/jdk17/bin/java"), version="17.0.9", major=17
        )
        with mock.patch.object(jm, "scan_java_installations", return_value=[install]):
            assert jm.get_java_for_mc("1.20.1") == "/jdk17/bin/java"

    def test_prefers_17_over_16_for_1_18_1(self):
        inst16 = jm.JavaInstallation(Path("/j16/java"), "16.0.2", 16)
        inst17 = jm.JavaInstallation(Path("/j17/java"), "17.0.9", 17)
        with mock.patch.object(jm, "scan_java_installations", return_value=[inst16, inst17]):
            assert jm.get_java_for_mc("1.18.1") == "/j17/java"

    def test_falls_back_to_16(self):
        inst16 = jm.JavaInstallation(Path("/j16/java"), "16.0.2", 16)
        with mock.patch.object(jm, "scan_java_installations", return_value=[inst16]):
            assert jm.get_java_for_mc("1.17") == "/j16/java"

    def test_auto_download_when_missing(self):
        install = jm.JavaInstallation(Path("/managed/j21/java"), "21.0.1", 21)
        with mock.patch.object(jm, "scan_java_installations", return_value=[]), \
                mock.patch.object(jm, "download_and_install_java", return_value=install) as dl:
            assert jm.get_java_for_mc("1.20.5") == "/managed/j21/java"
            dl.assert_called_once_with(21)

    def test_raises_not_found_when_download_fails(self):
        with mock.patch.object(jm, "scan_java_installations", return_value=[]), \
                mock.patch.object(
                    jm, "download_and_install_java",
                    side_effect=jm.JavaDownloadError("network down"),
                ):
            with pytest.raises(jm.JavaNotFoundError):
                jm.get_java_for_mc("1.20.1")

    def test_exception_hierarchy(self):
        assert issubclass(jm.JavaNotFoundError, jm.JavaManagerError)
        assert issubclass(jm.JavaDownloadError, jm.JavaManagerError)


# ---------------------------------------------------------------------------
# Adoptium 映射与 URL
# ---------------------------------------------------------------------------

class TestAdoptium:
    @pytest.mark.parametrize(
        ("system", "expected"),
        [("Windows", "windows"), ("Darwin", "mac"), ("Linux", "linux")],
    )
    def test_os_mapping(self, system, expected):
        with mock.patch.object(jm.platform, "system", return_value=system):
            assert jm.adoptium_os() == expected

    def test_os_mapping_unsupported(self):
        with mock.patch.object(jm.platform, "system", return_value="Plan9"):
            with pytest.raises(jm.JavaDownloadError):
                jm.adoptium_os()

    @pytest.mark.parametrize(
        ("machine", "expected"),
        [
            ("arm64", "aarch64"),
            ("aarch64", "aarch64"),
            ("x86_64", "x64"),
            ("AMD64", "x64"),
        ],
    )
    def test_arch_mapping(self, machine, expected):
        with mock.patch.object(jm.platform, "machine", return_value=machine):
            assert jm.adoptium_arch() == expected

    def test_arch_mapping_unsupported(self):
        with mock.patch.object(jm.platform, "machine", return_value="mips"):
            with pytest.raises(jm.JavaDownloadError):
                jm.adoptium_arch()

    def test_build_download_url(self):
        with mock.patch.object(jm.platform, "system", return_value="Darwin"), \
                mock.patch.object(jm.platform, "machine", return_value="arm64"):
            assert jm.build_download_url(17) == (
                "https://api.adoptium.net/v3/binary/latest/17/ga/mac/aarch64"
                "/jdk/hotspot/normal/eclipse"
            )

    def test_archive_filename_windows_zip(self):
        with mock.patch.object(jm.platform, "system", return_value="Windows"):
            assert jm._archive_filename(8) == "java-8.zip"

    def test_archive_filename_linux_targz(self):
        with mock.patch.object(jm.platform, "system", return_value="Linux"):
            assert jm._archive_filename(17) == "java-17.tar.gz"


# ---------------------------------------------------------------------------
# 解压 / 权限 / 安装
# ---------------------------------------------------------------------------

class TestExtraction:
    def _make_zip(self, tmp_path: Path) -> Path:
        src = tmp_path / "zsrc" / "jdk-17" / "bin"
        src.mkdir(parents=True)
        (src / "java").write_text("x")
        archive = tmp_path / "a.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            zf.write(src / "java", "jdk-17/bin/java")
        return archive

    def _make_tar(self, tmp_path: Path) -> Path:
        src = tmp_path / "tsrc" / "jdk-21"
        (src / "bin").mkdir(parents=True)
        java = src / "bin" / "java"
        java.write_text("x")
        java.chmod(0o755)
        archive = tmp_path / "a.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            tf.add(src, arcname="jdk-21")
        return archive

    def test_extract_zip_and_find(self, tmp_path):
        archive = self._make_zip(tmp_path)
        out = tmp_path / "out"
        jm.extract_archive(archive, out)
        found = jm.find_java_bin(out)
        assert found is not None
        assert found.name == "java"
        assert found.parent.name == "bin"

    def test_extract_tar_and_keep_exec(self, tmp_path):
        archive = self._make_tar(tmp_path)
        out = tmp_path / "out"
        jm.extract_archive(archive, out)
        found = jm.find_java_bin(out)
        assert found is not None
        assert found.stat().st_mode & 0o100

    def test_extract_unsupported_format(self, tmp_path):
        bogus = tmp_path / "x.rar"
        bogus.write_bytes(b"x")
        with pytest.raises(jm.JavaDownloadError):
            jm.extract_archive(bogus, tmp_path / "out")

    def test_zip_path_traversal_rejected(self, tmp_path):
        evil = tmp_path / "evil.zip"
        with zipfile.ZipFile(evil, "w") as zf:
            zf.writestr("../escape.txt", "bad")
        with pytest.raises(jm.JavaDownloadError):
            jm.extract_archive(evil, tmp_path / "out")

    def test_tar_path_traversal_rejected(self, tmp_path):
        evil = tmp_path / "evil.tar.gz"
        with tarfile.open(evil, "w:gz") as tf:
            info = tarfile.TarInfo("../escape.txt")
            info.size = 3
            tf.addfile(info, io.BytesIO(b"bad"))
        with pytest.raises(jm.JavaDownloadError):
            jm.extract_archive(evil, tmp_path / "out")

    def test_find_java_bin_missing(self, tmp_path):
        assert jm.find_java_bin(tmp_path) is None

    def test_apply_permissions_linux(self, tmp_path):
        java = tmp_path / "java"
        java.write_text("x")
        with mock.patch.object(jm.platform, "system", return_value="Linux"), \
                mock.patch.object(jm.os, "chmod") as chmod_mock:
            jm._apply_permissions(java)
        chmod_mock.assert_called_once_with(java, 0o755)

    def test_apply_permissions_skipped_on_windows(self, tmp_path):
        java = tmp_path / "java"
        java.write_text("x")
        with mock.patch.object(jm.platform, "system", return_value="Windows"), \
                mock.patch.object(jm.os, "chmod") as chmod_mock:
            jm._apply_permissions(java)
        chmod_mock.assert_not_called()

    def test_macos_quarantine_xattr(self, tmp_path):
        with mock.patch.object(jm.platform, "system", return_value="Darwin"), \
                mock.patch.object(jm.subprocess, "run") as run_mock:
            jm._remove_macos_quarantine(tmp_path / "home")
        run_mock.assert_called_once()
        args = run_mock.call_args.args[0]
        assert args[:4] == ["xattr", "-d", "com.apple.quarantine", "-r"]

    def test_macos_quarantine_skipped_on_linux(self):
        with mock.patch.object(jm.platform, "system", return_value="Linux"), \
                mock.patch.object(jm.subprocess, "run") as run_mock:
            jm._remove_macos_quarantine(Path("/x"))
        run_mock.assert_not_called()

    def test_download_and_install_end_to_end(self, tmp_path):
        jdk_dir = tmp_path / "jdk"
        prepared = self._make_tar(tmp_path)

        def fake_download(url, destination):
            destination = Path(destination)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(prepared.read_bytes())
            return destination

        with mock.patch.object(jm, "get_jdk_dir", return_value=jdk_dir), \
                mock.patch.object(jm, "_download_file", side_effect=fake_download), \
                mock.patch.object(jm, "read_java_version", return_value=("17.0.9", 17)):
            install = jm.download_and_install_java(17)

        assert install.path.is_file()
        assert install.major == 17
        assert install.version == "17.0.9"
        assert not (jdk_dir / "java-17.tar.gz").exists()


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
