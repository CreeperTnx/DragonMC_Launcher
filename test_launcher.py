"""launcher.py 的单元测试。

所有网络请求与子进程均通过 mock 隔离, 对解析/拼装结果做精确断言,
避免出现 "Ok/Err 均可" 的弱断言或占位常量。

运行方式:
    python3 -m pytest test_launcher.py -v
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import zipfile
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import pytest

import launcher as L
import launcher


# ---------------------------------------------------------------------------
# 测试夹具
# ---------------------------------------------------------------------------

def _version_json(**overrides) -> dict:
    data = {
        "id": "1.20.4",
        "type": "release",
        "mainClass": "net.minecraft.client.main.Main",
        "assetIndex": {
            "id": "17",
            "url": "https://example.com/assets/17.json",
            "sha1": "indexsha1",
            "size": 100,
        },
        "downloads": {
            "client": {
                "url": "https://example.com/client.jar",
                "sha1": "clientsha1",
                "size": 12345,
            }
        },
        "libraries": [
            {
                "name": "com.mojang:netty:1.8.8",
                "downloads": {
                    "artifact": {
                        "path": "com/mojang/netty/1.8.8/netty-1.8.8.jar",
                        "url": "https://example.com/netty.jar",
                        "sha1": "nettysha1",
                        "size": 10,
                    }
                },
            }
        ],
        "arguments": {
            "game": [
                "--username",
                "${auth_player_name}",
                "--version",
                "${version_name}",
                "--gameDir",
                "${game_directory}",
                "--assetsDir",
                "${assets_root}",
                "--assetIndex",
                "${assets_index_name}",
                "--uuid",
                "${auth_uuid}",
                "--accessToken",
                "${auth_access_token}",
                "--userType",
                "${user_type}",
            ],
            "jvm": [],
        },
    }
    data.update(overrides)
    return data


def _manifest(version_json: dict) -> dict:
    return {
        "versions": [
            {
                "id": version_json["id"],
                "url": "https://example.com/versions/%s.json" % version_json["id"],
                "sha1": "1" * 40,
            }
        ]
    }


@contextmanager
def _patched_network(version_json: dict, *, asset_objects=None):
    """隔离 launcher 的网络调用。"""
    manifest = _manifest(version_json)
    asset_index = json.dumps(
        {"objects": asset_objects or {}},
        ensure_ascii=False,
    )

    def fake_fetch(url, **kwargs):
        if "version_manifest" in url:
            return manifest
        return version_json

    def fake_download_file(url, destination, **kwargs):
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if "/versions/" in url:
            destination.write_text(json.dumps(version_json), encoding="utf-8")
        elif destination.name.endswith(".json"):
            destination.write_text(asset_index, encoding="utf-8")
        else:
            destination.write_bytes(b"file")
        return destination

    def fake_download_many(tasks, **kwargs):
        results = []
        for task in tasks:
            Path(task.destination).parent.mkdir(parents=True, exist_ok=True)
            Path(task.destination).write_bytes(b"file")
            results.append(
                launcher.downloader.DownloadResult(task=task, path=task.destination)
            )
        return results

    with mock.patch.object(launcher.downloader, "fetch_json", side_effect=fake_fetch), \
         mock.patch.object(launcher.downloader, "download_file", side_effect=fake_download_file), \
         mock.patch.object(launcher.downloader, "download_many", side_effect=fake_download_many):
        yield


def _make_launcher(tmp_path: Path, version_json: dict, **config_overrides) -> launcher.Launcher:
    java_path = config_overrides.pop("java_path", Path("/fake/bin/java"))
    cfg = launcher.LaunchConfig(
        game_dir=tmp_path,
        version_id=version_json["id"],
        java_path=java_path,
        **config_overrides,
    )
    return launcher.Launcher(cfg)


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------

class TestPureFunctions:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("Player", "a01e3843-e521-3998-958a-f459800e4d11"),
            ("Steve", "5627dd98-e6be-3c21-b8a8-e92344183641"),
            ("Notch", "b50ad385-829d-3141-a216-7e7d7539ba7f"),
        ],
    )
    def test_offline_uuid_known_vectors(self, name, expected):
        assert launcher.offline_uuid(name) == expected

    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("com.mojang:netty:1.8.8", ("com.mojang", "netty", "1.8.8", None)),
            (
                "org.lwjgl:lwjgl:3.3.1:natives-windows",
                ("org.lwjgl", "lwjgl", "3.3.1", "natives-windows"),
            ),
        ],
    )
    def test_parse_library_name(self, name, expected):
        assert launcher.parse_library_name(name) == expected

    def test_parse_library_name_invalid(self):
        with pytest.raises(ValueError, match="非法的库坐标"):
            launcher.parse_library_name("not-a-coordinate")

    @pytest.mark.parametrize(
        ("name", "classifier", "expected"),
        [
            ("com.mojang:netty:1.8.8", None, "com/mojang/netty/1.8.8/netty-1.8.8.jar"),
            (
                "org.lwjgl:lwjgl:3.3.1",
                "natives-windows",
                "org/lwjgl/lwjgl/3.3.1/lwjgl-3.3.1-natives-windows.jar",
            ),
        ],
    )
    def test_library_artifact_path(self, name, classifier, expected):
        assert launcher.library_artifact_path(name, classifier) == expected

    @pytest.mark.parametrize(
        ("rules", "os_name", "expected"),
        [
            (None, "linux", True),
            ([{"action": "allow"}], "linux", True),
            ([{"action": "allow", "os": {"name": "linux"}}], "linux", True),
            ([{"action": "allow", "os": {"name": "linux"}}], "windows", False),
            (
                [{"action": "allow"}, {"action": "disallow", "os": {"name": "osx"}}],
                "osx",
                False,
            ),
            (
                [{"action": "allow"}, {"action": "disallow", "os": {"name": "osx"}}],
                "linux",
                True,
            ),
            (
                [{"action": "disallow", "os": {"name": "osx"}}, {"action": "allow"}],
                "osx",
                True,
            ),
        ],
    )
    def test_library_allowed_on_os(self, rules, os_name, expected):
        assert launcher.library_allowed_on_os(rules, os_name) is expected

    def test_resolve_native_classifier(self):
        library = {
            "name": "org.lwjgl:lwjgl:3.3.1",
            "natives": {"windows": "natives-windows", "linux": "natives-linux"},
        }
        assert launcher.resolve_native_classifier(library, "windows") == "natives-windows"
        assert launcher.resolve_native_classifier(library, "osx") is None
        assert launcher.resolve_native_classifier({"name": "x"}, "windows") is None


# ---------------------------------------------------------------------------
# 启动配置
# ---------------------------------------------------------------------------

class TestLaunchConfig:
    def test_default_dirs_under_game_dir(self, tmp_path):
        cfg = launcher.LaunchConfig(game_dir=tmp_path, version_id="1.20.4")
        dirs = cfg.derived_dirs()
        assert dirs["assets"] == tmp_path / "assets"
        assert dirs["libraries"] == tmp_path / "libraries"
        assert dirs["versions"] == tmp_path / "versions"
        assert dirs["natives"] == tmp_path / "versions" / "1.20.4" / "natives"

    def test_custom_dirs_overridden(self, tmp_path):
        assets = tmp_path / "myassets"
        cfg = launcher.LaunchConfig(
            game_dir=tmp_path, version_id="1.20.4", assets_dir=assets
        )
        assert cfg.derived_dirs()["assets"] == assets

    def test_uuid_uses_offline_when_not_set(self):
        cfg = launcher.LaunchConfig(game_dir=Path("/g"), version_id="1.0", player_name="Notch")
        assert cfg.uuid == "b50ad385-829d-3141-a216-7e7d7539ba7f"

    def test_uuid_explicit_takes_precedence(self):
        cfg = launcher.LaunchConfig(
            game_dir=Path("/g"), version_id="1.0", auth_uuid="0" * 32
        )
        assert cfg.uuid == "0" * 32


# ---------------------------------------------------------------------------
# 元数据获取
# ---------------------------------------------------------------------------

class TestVersionResolution:
    def test_get_version_json_resolves_from_manifest(self, tmp_path):
        vj = _version_json()
        with _patched_network(vj):
            launcher_inst = _make_launcher(tmp_path, vj)
            result = launcher_inst.get_version_json()
            assert result["id"] == "1.20.4"
            assert result["mainClass"] == "net.minecraft.client.main.Main"

    def test_get_version_json_caches(self, tmp_path):
        vj = _version_json()
        with _patched_network(vj) as _:
            launcher_inst = _make_launcher(tmp_path, vj)
            launcher_inst.get_version_json()
            launcher_inst.get_version_json()
        with mock.patch.object(
            launcher.downloader, "fetch_json", side_effect=AssertionError("不应再次请求")
        ):
            assert launcher_inst.get_version_json()["id"] == "1.20.4"

    def test_get_version_json_missing_version(self, tmp_path):
        vj = _version_json(id="1.20.4")
        empty_manifest = {"versions": []}
        with mock.patch.object(
            launcher.downloader, "fetch_json", return_value=empty_manifest
        ):
            launcher_inst = _make_launcher(tmp_path, vj)
            with pytest.raises(launcher.LauncherError, match="找不到版本"):
                launcher_inst.get_version_json()

    def test_get_version_json_missing_url(self, tmp_path):
        vj = _version_json()
        manifest = {"versions": [{"id": "1.20.4"}]}
        with mock.patch.object(
            launcher.downloader, "fetch_json", return_value=manifest
        ):
            launcher_inst = _make_launcher(tmp_path, vj)
            with pytest.raises(launcher.LauncherError, match="缺少下载地址"):
                launcher_inst.get_version_json()


class TestJavaResolution:
    def test_java_path_from_config(self, tmp_path):
        vj = _version_json()
        launcher_inst = _make_launcher(tmp_path, vj, java_path=Path("/opt/java/bin/java"))
        assert launcher_inst.get_java_path() == Path("/opt/java/bin/java")

    def test_java_path_resolved_when_unset(self, tmp_path):
        vj = _version_json()
        cfg = launcher.LaunchConfig(
            game_dir=tmp_path, version_id=vj["id"], java_path=None
        )
        launcher_inst = launcher.Launcher(cfg)
        with mock.patch.object(
            launcher.java_manager,
            "get_java_for_mc",
            return_value=Path("/managed/java/bin/java"),
        ) as mocked:
            assert launcher_inst.get_java_path() == Path("/managed/java/bin/java")
            mocked.assert_called_once_with("1.20.4", auto_install=True)

    def test_java_path_unavailable_raises(self, tmp_path):
        vj = _version_json()
        cfg = launcher.LaunchConfig(
            game_dir=tmp_path, version_id=vj["id"], java_path=None
        )
        launcher_inst = launcher.Launcher(cfg)
        with mock.patch.object(
            launcher.java_manager, "get_java_for_mc", return_value=None
        ):
            with pytest.raises(launcher.LauncherError, match="未找到"):
                launcher_inst.get_java_path()


# ---------------------------------------------------------------------------
# 库与 classpath
# ---------------------------------------------------------------------------

class TestLibraryCollection:
    def test_collect_tasks_artifact_and_native(self, tmp_path):
        vj = _version_json(
            libraries=[
                {
                    "name": "com.mojang:netty:1.8.8",
                    "downloads": {
                        "artifact": {
                            "path": "com/mojang/netty/1.8.8/netty-1.8.8.jar",
                            "url": "https://example.com/netty.jar",
                            "sha1": "s1",
                            "size": 10,
                        }
                    },
                },
                {
                    "name": "org.lwjgl:lwjgl:3.3.1",
                    "natives": {"linux": "natives-linux"},
                    "downloads": {
                        "artifact": {
                            "path": "org/lwjgl/lwjgl/3.3.1/lwjgl-3.3.1.jar",
                            "url": "https://example.com/lwjgl.jar",
                            "sha1": "s2",
                            "size": 20,
                        },
                        "classifiers": {
                            "natives-linux": {
                                "path": "org/lwjgl/lwjgl/3.3.1/lwjgl-3.3.1-natives-linux.jar",
                                "url": "https://example.com/lwjgl-native.jar",
                                "sha1": "s3",
                                "size": 30,
                            }
                        },
                    },
                },
            ]
        )
        launcher_inst = _make_launcher(tmp_path, vj)
        with mock.patch.object(launcher, "mc_os_name", lambda: "linux"):
            tasks, classpath, natives = launcher_inst._collect_library_tasks(vj)

        urls = {t.url: t for t in tasks}
        assert "https://example.com/netty.jar" in urls
        assert "https://example.com/lwjgl-native.jar" in urls
        # artifact 进 classpath, native 不进
        assert len(classpath) == 2
        assert classpath[0] == tmp_path / "libraries" / "com/mojang/netty/1.8.8/netty-1.8.8.jar"
        assert any("lwjgl-3.3.1.jar" in str(c) for c in classpath)
        assert not any("natives" in str(c) for c in classpath)
        assert len(natives) == 1
        assert natives[0]["destination"] == (
            tmp_path / "libraries" / "org/lwjgl/lwjgl/3.3.1/lwjgl-3.3.1-natives-linux.jar"
        )

    def test_collect_tasks_filters_other_os(self, tmp_path):
        vj = _version_json(
            libraries=[
                {
                    "name": "com.evil:winonly:1.0",
                    "rules": [{"action": "allow", "os": {"name": "windows"}}],
                    "downloads": {
                        "artifact": {
                            "path": "x/y/z-1.0.jar",
                            "url": "https://example.com/winonly.jar",
                        }
                    },
                }
            ]
        )
        launcher_inst = _make_launcher(tmp_path, vj)
        with mock.patch.object(launcher, "mc_os_name", lambda: "linux"):
            tasks, classpath, natives = launcher_inst._collect_library_tasks(vj)
        assert tasks == []
        assert classpath == []
        assert natives == []

    def test_collect_tasks_maven_fallback(self, tmp_path):
        vj = _version_json(
            libraries=[{"name": "com.example:lib:1.0"}]
        )
        launcher_inst = _make_launcher(tmp_path, vj)
        tasks, _classpath, _natives = launcher_inst._collect_library_tasks(vj)
        assert len(tasks) == 1
        expected_path = "com/example/lib/1.0/lib-1.0.jar"
        assert tasks[0].destination == tmp_path / "libraries" / expected_path
        assert tasks[0].url == launcher.LIBRARIES_BASE + expected_path

    def test_build_classpath_includes_client_jar(self, tmp_path):
        vj = _version_json()
        with _patched_network(vj):
            launcher_inst = _make_launcher(tmp_path, vj)
            classpath = launcher_inst.build_classpath()
        entries = classpath.split(os.pathsep)
        assert entries[-1] == str(tmp_path / "versions" / "1.20.4" / "1.20.4.jar")
        assert any("netty-1.8.8.jar" in e for e in entries)


# ---------------------------------------------------------------------------
# 参数构建
# ---------------------------------------------------------------------------

class TestArgumentBuilding:
    def test_substitute(self):
        variables = {"auth_player_name": "Steve", "n": "1"}
        assert launcher.Launcher._substitute("--name ${auth_player_name}", variables) == "--name Steve"
        assert launcher.Launcher._substitute("${missing}", variables) == "${missing}"

    def test_build_jvm_args_defaults(self, tmp_path):
        vj = _version_json()
        launcher_inst = _make_launcher(tmp_path, vj)
        args = launcher_inst.build_jvm_args()
        assert args[0] == "-Xmx2G"
        assert any(a.startswith("-Djava.library.path=") for a in args)

    def test_build_jvm_args_override(self, tmp_path):
        vj = _version_json()
        launcher_inst = _make_launcher(tmp_path, vj, jvm_args=["-Xmx4G"])
        args = launcher_inst.build_jvm_args()
        assert args[0] == "-Xmx4G"
        assert "-Xmx2G" not in args

    def test_build_jvm_args_extra_and_logging(self, tmp_path):
        vj = _version_json(
            logging={
                "client": {
                    "file": {
                        "id": "log4j2.xml",
                        "url": "https://example.com/log4j2.xml",
                        "sha1": "logsha1",
                    }
                }
            }
        )
        with _patched_network(vj):
            launcher_inst = _make_launcher(tmp_path, vj)
            launcher_inst.prepare()
            args = launcher_inst.build_jvm_args()
        assert any("log4j2.configurationFile" in a for a in args)

    def test_build_game_args_substitution(self, tmp_path):
        vj = _version_json()
        with _patched_network(vj):
            launcher_inst = _make_launcher(tmp_path, vj, player_name="Steve")
            args = launcher_inst.build_game_args()
        assert args[args.index("--username") + 1] == "Steve"
        assert args[args.index("--version") + 1] == "1.20.4"
        assert args[args.index("--gameDir") + 1] == str(tmp_path)
        assert args[args.index("--assetIndex") + 1] == "17"
        assert args[args.index("--uuid") + 1] == launcher.offline_uuid("Steve")

    def test_build_game_args_feature_rules(self, tmp_path):
        vj = _version_json(
            arguments={
                "game": [
                    {"value": ["--demo"], "rules": [{"action": "allow", "features": {"is_demo_user": True}}]},
                    {"value": ["--width", "${resolution_width}"], "rules": [{"action": "allow", "features": {"has_custom_resolution": True}}]},
                    {"value": ["--never"], "rules": [{"action": "allow", "features": {"has_quick_plays_support": True}}]},
                ]
            }
        )
        with _patched_network(vj):
            launcher_inst = _make_launcher(
                tmp_path, vj, demo=True, resolution=(1280, 720)
            )
            args = launcher_inst.build_game_args()
        assert "--demo" in args
        assert "--width" in args
        assert args[args.index("--width") + 1] == "1280"
        assert "--never" not in args

    def test_build_game_args_legacy(self, tmp_path):
        vj = _version_json(
            arguments=None,
            minecraftArguments="--username ${auth_player_name} --version ${version_name}",
        )
        with _patched_network(vj):
            launcher_inst = _make_launcher(tmp_path, vj, player_name="Alice")
            args = launcher_inst.build_game_args()
        assert args[args.index("--username") + 1] == "Alice"
        assert args[args.index("--version") + 1] == "1.20.4"

    def test_build_game_args_missing_raises(self, tmp_path):
        vj = _version_json(arguments=None)
        with _patched_network(vj):
            launcher_inst = _make_launcher(tmp_path, vj)
            with pytest.raises(launcher.LauncherError, match="缺少游戏参数"):
                launcher_inst.build_game_args()

    def test_build_game_args_resolution_and_fullscreen_appended(self, tmp_path):
        vj = _version_json(arguments={"game": ["--username", "${auth_player_name}"]})
        with _patched_network(vj):
            launcher_inst = _make_launcher(
                tmp_path, vj, resolution=(800, 600), fullscreen=True
            )
            args = launcher_inst.build_game_args()
        assert "--width" in args and args[args.index("--width") + 1] == "800"
        assert "--height" in args and args[args.index("--height") + 1] == "600"
        assert "--fullscreen" in args

    def test_build_command_structure(self, tmp_path):
        vj = _version_json()
        with _patched_network(vj):
            launcher_inst = _make_launcher(tmp_path, vj)
            command = launcher_inst.build_command()
        assert command[0] == str(Path("/fake/bin/java"))
        assert "-cp" in command
        cp_index = command.index("-cp")
        assert command[cp_index + 2] == "net.minecraft.client.main.Main"

    def test_build_command_missing_main_class_raises(self, tmp_path):
        vj = _version_json()
        del vj["mainClass"]
        with _patched_network(vj):
            launcher_inst = _make_launcher(tmp_path, vj)
            with pytest.raises(launcher.LauncherError, match="mainClass"):
                launcher_inst.build_command()


# ---------------------------------------------------------------------------
# prepare 下载编排
# ---------------------------------------------------------------------------

class TestPrepare:
    def test_prepare_downloads_everything(self, tmp_path):
        vj = _version_json()
        captured = {"files": [], "batches": 0}

        def fake_download_file(url, destination, **kwargs):
            destination = Path(destination)
            destination.parent.mkdir(parents=True, exist_ok=True)
            if "/versions/" in url:
                destination.write_text(json.dumps(vj), encoding="utf-8")
            elif destination.name.endswith(".json"):
                destination.write_text(json.dumps({"objects": {}}), encoding="utf-8")
            else:
                destination.write_bytes(b"f")
            captured["files"].append(str(destination))
            return destination

        def fake_download_many(tasks, **kwargs):
            captured["batches"] += 1
            for t in tasks:
                Path(t.destination).parent.mkdir(parents=True, exist_ok=True)
                Path(t.destination).write_bytes(b"f")
            return [
                launcher.downloader.DownloadResult(task=t, path=t.destination)
                for t in tasks
            ]

        with _patched_network(vj), \
             mock.patch.object(launcher.downloader, "download_file", side_effect=fake_download_file), \
             mock.patch.object(launcher.downloader, "download_many", side_effect=fake_download_many):
            launcher_inst = _make_launcher(tmp_path, vj)
            launcher_inst.prepare()

        # 客户端 jar、assetIndex 落盘
        assert (tmp_path / "versions" / "1.20.4" / "1.20.4.jar").is_file()
        assert (tmp_path / "assets" / "indexes" / "17.json").is_file()
        assert (tmp_path / "libraries" / "com/mojang/netty/1.8.8/netty-1.8.8.jar").is_file()
        assert captured["batches"] >= 1

    def test_prepare_raises_on_failed_library(self, tmp_path):
        vj = _version_json()
        with _patched_network(vj):
            with mock.patch.object(
                launcher.downloader,
                "download_many",
                return_value=[
                    launcher.downloader.DownloadResult(
                        task=launcher.downloader.DownloadTask(
                            url="https://example.com/x.jar",
                            destination=tmp_path / "x.jar",
                        ),
                        path=None,
                        error=RuntimeError("boom"),
                    )
                ],
            ):
                launcher_inst = _make_launcher(tmp_path, vj)
                with pytest.raises(launcher.LauncherError, match="下载库失败"):
                    launcher_inst.prepare()

    def test_prepare_raises_on_failed_asset(self, tmp_path):
        vj = _version_json()
        asset_index = json.dumps(
            {"objects": {"deadbeef": {"hash": "deadbeef", "size": 1}}}
        )

        def fake_download_many(tasks, **kwargs):
            results = []
            for task in tasks:
                # 资源下载失败、库下载成功, 确保走到 asset 失败分支
                # (prepare 先下载库, 若库也失败则无法覆盖资源失败路径)
                if "resources.download.minecraft.net" in task.url:
                    results.append(
                        launcher.downloader.DownloadResult(
                            task=task, path=None, error=RuntimeError("asset boom")
                        )
                    )
                else:
                    Path(task.destination).parent.mkdir(parents=True, exist_ok=True)
                    Path(task.destination).write_bytes(b"f")
                    results.append(
                        launcher.downloader.DownloadResult(
                            task=task, path=task.destination
                        )
                    )
            return results

        with _patched_network(vj):
            with mock.patch.object(
                launcher.downloader, "download_file",
                side_effect=lambda url, dest, **kw: (
                    Path(dest).parent.mkdir(parents=True, exist_ok=True),
                    Path(dest).write_text(
                        json.dumps(vj) if "/versions/" in url
                        else asset_index if dest.name.endswith(".json") else "",
                        encoding="utf-8",
                    ),
                    Path(dest),
                )[2],
            ), mock.patch.object(
                launcher.downloader,
                "download_many",
                side_effect=fake_download_many,
            ):
                launcher_inst = _make_launcher(tmp_path, vj)
                with pytest.raises(launcher.LauncherError, match="下载资源失败"):
                    launcher_inst.prepare()

    def test_asset_task_urls_correct(self, tmp_path):
        vj = _version_json()
        seen = []

        def fake_download_many(tasks, **kwargs):
            for t in tasks:
                seen.append(t.url)
                Path(t.destination).parent.mkdir(parents=True, exist_ok=True)
                Path(t.destination).write_bytes(b"f")
            return [
                launcher.downloader.DownloadResult(task=t, path=t.destination)
                for t in tasks
            ]

        with _patched_network(vj, asset_objects={"abcdef0123456789": {"hash": "abcdef0123456789", "size": 7}}), \
             mock.patch.object(launcher.downloader, "download_many", side_effect=fake_download_many):
            launcher_inst = _make_launcher(tmp_path, vj)
            launcher_inst._download_assets(vj)

        assert "https://resources.download.minecraft.net/ab/abcdef0123456789" in seen


# ---------------------------------------------------------------------------
# 安全回归
# ---------------------------------------------------------------------------

class TestSecurity:
    def test_version_json_sha1_failure_is_fatal(self, tmp_path):
        vj = _version_json()
        manifest = _manifest(vj)
        with mock.patch.object(
            launcher.downloader, "fetch_json", return_value=manifest
        ), mock.patch.object(
            launcher.downloader,
            "download_file",
            side_effect=launcher.downloader.DownloadError("SHA1 校验失败"),
        ) as download:
            launcher_inst = _make_launcher(tmp_path, vj)
            with pytest.raises(launcher.LauncherError, match="下载或校验版本 JSON 失败"):
                launcher_inst.get_version_json()

        assert download.call_args.kwargs["sha1"] == "1" * 40

    def test_version_json_missing_sha1_is_rejected(self, tmp_path):
        vj = _version_json()
        manifest = _manifest(vj)
        del manifest["versions"][0]["sha1"]
        with mock.patch.object(
            launcher.downloader, "fetch_json", return_value=manifest
        ), mock.patch.object(launcher.downloader, "download_file") as download:
            launcher_inst = _make_launcher(tmp_path, vj)
            with pytest.raises(launcher.LauncherError, match="sha1 校验值"):
                launcher_inst.get_version_json()
        download.assert_not_called()

    def test_native_extraction_rejects_zip_slip(self, tmp_path):
        vj = _version_json()
        launcher_inst = _make_launcher(tmp_path, vj)
        jar = tmp_path / "native.jar"
        with zipfile.ZipFile(jar, "w") as archive:
            archive.writestr("libnative.so", b"ok")
            archive.writestr("../../escape.txt", b"bad")
        entries = [{"destination": str(jar), "extract": {}}]

        with mock.patch.object(
            launcher_inst,
            "_collect_library_tasks",
            return_value=([], [], entries),
        ):
            launcher_inst._extract_natives(vj)

        natives_dir = launcher_inst._dirs["natives"]
        assert (natives_dir / "libnative.so").read_bytes() == b"ok"
        escape_path = (natives_dir / "../../escape.txt").resolve()
        assert not escape_path.exists()

    def test_logging_config_rejects_path_traversal(self, tmp_path):
        vj = _version_json(
            logging={
                "client": {
                    "file": {
                        "id": "../../evil.xml",
                        "url": "https://example.com/evil.xml",
                        "sha1": "0" * 40,
                    }
                }
            }
        )
        launcher_inst = _make_launcher(tmp_path, vj)
        with mock.patch.object(launcher.downloader, "download_file") as download:
            with pytest.raises(launcher.LauncherError, match="日志配置文件名非法"):
                launcher_inst._download_logging_config(vj)
        download.assert_not_called()

    def test_asset_index_id_rejects_path_traversal(self, tmp_path):
        vj = _version_json(
            assetIndex={
                "id": "../../evil",
                "url": "https://example.com/evil.json",
                "sha1": "0" * 40,
            }
        )
        launcher_inst = _make_launcher(tmp_path, vj)
        with mock.patch.object(launcher.downloader, "download_file") as download:
            with pytest.raises(launcher.LauncherError, match="assetIndex id 非法"):
                launcher_inst._download_assets(vj)
        download.assert_not_called()

    def test_asset_objects_reject_non_hex_hash(self, tmp_path):
        vj = _version_json()
        objects = {
            "../../evil": {"hash": "0" * 40, "size": 1},
            "not-hex": {"hash": "0" * 40, "size": 1},
        }
        with _patched_network(vj, asset_objects=objects), mock.patch.object(
            launcher.downloader, "download_many"
        ) as download_many:
            launcher_inst = _make_launcher(tmp_path, vj)
            launcher_inst._download_assets(vj)
        download_many.assert_not_called()


# ---------------------------------------------------------------------------
# 子进程生命周期
# ---------------------------------------------------------------------------

class FakePopen:
    """subprocess.Popen 的可控替身。"""

    def __init__(
        self,
        stdout: str = "out line 1\nout line 2\n",
        stderr: str = "err line\n",
        poll_sequence=None,
        wait_return: int = 0,
        wait_raises=None,
    ):
        self.pid = 4242
        self.stdout = io.StringIO(stdout)
        self.stderr = io.StringIO(stderr)
        self._poll = iter(poll_sequence) if poll_sequence else iter([None, None, 0])
        self._wait_return = wait_return
        self._wait_raises = list(wait_raises or [])
        # 镜像真实 subprocess.Popen: returncode 初始为 None, 由 poll/wait 更新
        self.returncode = None
        self.terminated = False
        self.killed = False
        self.wait_args = []

    def poll(self):
        try:
            code = next(self._poll)
        except StopIteration:
            code = 0
        if code is not None:
            self.returncode = code
        return code

    def wait(self, timeout=None):
        self.wait_args.append(timeout)
        if self._wait_raises:
            raise self._wait_raises.pop(0)
        self.returncode = self._wait_return
        return self._wait_return

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True


class TestGameProcess:
    def test_pid_and_is_alive(self):
        popen = FakePopen(poll_sequence=[None, 0])
        process = launcher.GameProcess(popen)
        assert process.pid == 4242
        assert process.is_alive() is True
        # 再次 poll 推进迭代器, 进程已退出
        assert process.is_alive() is False

    def test_wait_returns_code(self):
        popen = FakePopen(wait_return=42)
        process = launcher.GameProcess(popen)
        assert process.wait() == 42
        assert process.returncode == 42

    def test_stop_clean_exit(self):
        popen = FakePopen(poll_sequence=[None, 0], wait_return=0)
        process = launcher.GameProcess(popen)
        code = process.stop(grace_seconds=1)
        assert code == 0
        assert popen.terminated is True
        assert popen.killed is False

    def test_stop_kills_after_timeout(self):
        popen = FakePopen(
            poll_sequence=[None, None, None],
            wait_raises=[subprocess.TimeoutExpired(cmd="x", timeout=1)],
            wait_return=-9,
        )
        process = launcher.GameProcess(popen)
        code = process.stop(grace_seconds=0.01)
        assert popen.terminated is True
        assert popen.killed is True
        assert code == -9

    def test_stop_noop_when_already_exited(self):
        popen = FakePopen(poll_sequence=[0], wait_return=0)
        process = launcher.GameProcess(popen)
        code = process.stop()
        assert code == 0
        assert popen.terminated is False
        assert popen.killed is False

    def test_output_forwarded_to_callback(self):
        popen = FakePopen(stdout="hello\nworld\n", stderr="boom\n")
        captured = []
        process = launcher.GameProcess(popen, on_output=lambda line, name: captured.append((name, line)))
        process.wait()
        # 等待守护线程读完
        for reader in process._reader_threads:
            reader.join(timeout=5)
        lines = {name for name, _ in captured}
        assert "stdout" in lines and "stderr" in lines
        texts = [text for _, text in captured]
        assert "hello" in texts and "world" in texts and "boom" in texts

    def test_launch_wires_popen(self, tmp_path):
        recorded = {}

        def fake_popen(command, **kwargs):
            recorded["command"] = list(command)
            recorded["kwargs"] = kwargs
            return FakePopen(stdout="", stderr="")

        with mock.patch.object(subprocess, "Popen", side_effect=fake_popen):
            process = launcher.GameProcess.launch(
                ["/bin/echo", "hi"], cwd=tmp_path, env={"A": "B"}
            )

        assert recorded["command"] == ["/bin/echo", "hi"]
        assert recorded["kwargs"]["cwd"] == str(tmp_path)
        assert recorded["kwargs"]["env"] == {"A": "B"}
        assert recorded["kwargs"]["stdout"] == subprocess.PIPE
        assert process.pid == 4242


# ---------------------------------------------------------------------------
# Launcher.launch 端到端
# ---------------------------------------------------------------------------

class TestLaunchEndToEnd:
    def test_launch_runs_prepare_and_builds_command(self, tmp_path):
        vj = _version_json()
        with _patched_network(vj):
            with mock.patch.object(
                launcher.GameProcess, "launch", return_value=mock.Mock(pid=7777)
            ) as launch_mock:
                launcher_inst = _make_launcher(tmp_path, vj)
                process = launcher_inst.launch()

        assert process.pid == 7777
        command = launch_mock.call_args.args[0]
        assert command[0] == str(Path("/fake/bin/java"))
        assert "net.minecraft.client.main.Main" in command
        assert launch_mock.call_args.kwargs["cwd"] == tmp_path

    def test_launch_skip_prepare(self, tmp_path):
        vj = _version_json()
        with _patched_network(vj):
            with mock.patch.object(
                launcher.Launcher, "prepare", side_effect=AssertionError("不应调用 prepare")
            ), mock.patch.object(
                launcher.GameProcess, "launch", return_value=mock.Mock()
            ) as launch_mock:
                launcher_inst = _make_launcher(tmp_path, vj)
                launcher_inst.launch(prepare=False)
        assert launch_mock.called
