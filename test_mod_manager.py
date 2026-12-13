"""mod_manager 的 Modrinth 下载安全回归测试。"""

from pathlib import Path
from unittest import mock

import pytest

import mod_manager


def _versions(filename="sodium.jar", sha1="a" * 40):
    return [
        {
            "files": [
                {
                    "primary": True,
                    "url": "https://cdn.modrinth.com/data/sodium/sodium.jar",
                    "filename": filename,
                    "hashes": {"sha1": sha1},
                    "size": 4,
                }
            ]
        }
    ]


def test_download_modrinth_uses_safe_filename_and_sha1(tmp_path):
    def fake_download(url, destination, **kwargs):
        destination = Path(destination)
        destination.write_bytes(b"mod!")
        return destination

    with mock.patch.object(
        mod_manager.downloader, "fetch_json", return_value=_versions()
    ), mock.patch.object(
        mod_manager.downloader, "download_file", side_effect=fake_download
    ) as download:
        result = mod_manager.download_modrinth(
            "sodium", "1.20.1", "fabric", tmp_path / "mods"
        )

    assert result == tmp_path / "mods" / "sodium.jar"
    assert result.read_bytes() == b"mod!"
    assert download.call_args.kwargs["sha1"] == "a" * 40


@pytest.mark.parametrize(
    "filename",
    ["../../evil.jar", "/tmp/evil.jar", "..\\evil.jar", "nested/evil.jar"],
)
def test_download_modrinth_rejects_path_traversal(tmp_path, filename):
    with mock.patch.object(
        mod_manager.downloader,
        "fetch_json",
        return_value=_versions(filename=filename),
    ), mock.patch.object(mod_manager.downloader, "download_file") as download:
        with pytest.raises(ValueError, match="文件名非法"):
            mod_manager.download_modrinth(
                "sodium", "1.20.1", "fabric", tmp_path / "mods"
            )
    download.assert_not_called()


@pytest.mark.parametrize("sha1", [None, "", "abc", "g" * 40])
def test_download_modrinth_rejects_missing_or_invalid_sha1(tmp_path, sha1):
    with mock.patch.object(
        mod_manager.downloader,
        "fetch_json",
        return_value=_versions(sha1=sha1),
    ), mock.patch.object(mod_manager.downloader, "download_file") as download:
        with pytest.raises(mod_manager.downloader.DownloadError, match="有效 sha1"):
            mod_manager.download_modrinth(
                "sodium", "1.20.1", "fabric", tmp_path / "mods"
            )
    download.assert_not_called()
