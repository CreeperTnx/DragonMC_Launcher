"""DragonMC Launcher 通用文件下载模块。

特性:
1. 流式下载, 支持进度回调;
2. SHA1 校验与文件大小校验, 已存在且有效的文件自动跳过;
3. 网络失败自动重试 (指数退避);
4. 先写入 ``.part`` 临时文件, 成功后再原子替换, 避免半成品文件;
5. 支持多线程批量下载。

Minecraft 的资源文件 (客户端 jar、libraries、assets) 均使用 SHA1 校验,
可直接通过 ``DownloadTask.sha1`` 传入。
"""

from __future__ import annotations

import hashlib
import http.client
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, List, Optional, Sequence, Union

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30.0
DEFAULT_RETRIES = 3
DEFAULT_RETRY_DELAY = 1.0
DEFAULT_CHUNK_SIZE = 64 * 1024
DEFAULT_MAX_WORKERS = 8

USER_AGENT = "DragonMC-Launcher/1.0"

# 这些 HTTP 状态码通常由临时故障或限流引起, 值得重试
RETRYABLE_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})

# progress(已下载字节数, 总字节数或 None)
ProgressCallback = Callable[[int, Optional[int]], None]

__all__ = [
    "DownloadError",
    "DownloadTask",
    "DownloadResult",
    "download_file",
    "download_many",
    "fetch_json",
    "sha1_of_file",
    "safe_component",
    "validate_within",
    "is_hex_digest",
]


class DownloadError(RuntimeError):
    """下载或校验失败。"""


@dataclass(frozen=True)
class DownloadTask:
    """单个下载任务。"""

    url: str
    destination: Path
    sha1: Optional[str] = None
    size: Optional[int] = None


@dataclass(frozen=True)
class DownloadResult:
    """单个下载任务的执行结果。"""

    task: DownloadTask
    path: Optional[Path]
    error: Optional[BaseException] = None

    @property
    def ok(self) -> bool:
        return self.error is None


# ---------------------------------------------------------------------------
# 校验与工具
# ---------------------------------------------------------------------------

def sha1_of_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """计算文件的 SHA1 十六进制摘要。"""
    digest = hashlib.sha1()
    with open(path, "rb") as file_obj:
        while True:
            chunk = file_obj.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def safe_component(value: Any) -> str:
    """把远端提供的路径组件收敛为安全的单段文件名。

    拒绝空值、路径分隔符、``..`` 穿越、绝对路径与 NUL 字节, 防止
    ``base_dir / value`` 之类的拼接写出目标目录 (例如 Modrinth 文件名、
    Mojang 日志配置 id、assetIndex id 等)。
    """
    if not isinstance(value, str):
        raise DownloadError(f"路径组件必须是字符串: {value!r}")
    if "\x00" in value:
        raise DownloadError("路径组件包含空字节")

    normalized = value.replace("\\", "/")
    parts = PurePosixPath(normalized).parts
    # 空串、单段 "." / ".."、多段 (含绝对路径首段 "/")、含 ".." 段均拒绝
    if not parts or parts[-1] in (".", "..") or any(p == ".." for p in parts) or len(parts) > 1:
        raise DownloadError(f"非法路径组件: {value!r}")
    return parts[-1]


def validate_within(base: Union[str, Path], target: Union[str, Path]) -> None:
    """校验 target 解析后位于 base 目录之内, 否则抛出 :class:`DownloadError`。

    用于解压 (Zip-Slip) 与远端控制路径拼接的兜底校验。
    """
    base_resolved = Path(base).resolve()
    target_resolved = Path(target).resolve()
    if target_resolved != base_resolved and base_resolved not in target_resolved.parents:
        raise DownloadError(f"路径越界: {target} (base={base})")


def is_hex_digest(value: Any, *, min_len: int = 1) -> bool:
    """判断 value 是否为非空十六进制串 (用于 asset_hash 等远端字段白名单)。"""
    return (
        isinstance(value, str)
        and len(value) >= min_len
        and re.fullmatch(r"[0-9a-fA-F]+", value) is not None
    )


def _build_request(url: str, accept: Optional[str] = None) -> urllib.request.Request:
    headers = {"User-Agent": USER_AGENT}
    if accept:
        headers["Accept"] = accept
    return urllib.request.Request(url, headers=headers)


def _notify(
    progress: Optional[ProgressCallback],
    downloaded: int,
    total: Optional[int],
) -> None:
    """安全地调用进度回调, 回调异常不影响下载本身。"""
    if progress is None:
        return
    try:
        progress(downloaded, total)
    except Exception:  # 进度回调属于外部代码, 不应中断下载
        logger.exception("进度回调执行失败")


def _is_cached(destination: Path, sha1: Optional[str], size: Optional[int]) -> bool:
    """判断目标文件是否已存在且通过校验。"""
    if not destination.is_file():
        return False

    if size is not None and destination.stat().st_size != size:
        return False

    if sha1 is not None:
        return sha1_of_file(destination) == sha1.lower()

    # 没有校验信息时, 只要文件存在即视为已下载
    return True


# ---------------------------------------------------------------------------
# 重试
# ---------------------------------------------------------------------------

def _run_with_retries(
    operation: Callable[[], Any],
    *,
    retries: int,
    retry_delay: float,
    description: str,
) -> Any:
    """执行 operation, 对网络错误与校验失败进行指数退避重试。"""
    last_error: Optional[BaseException] = None

    for attempt in range(retries + 1):
        try:
            return operation()
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code not in RETRYABLE_STATUS:
                raise DownloadError(
                    f"{description} 失败: HTTP {exc.code}"
                ) from exc
            last_error = exc
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
            last_error = exc
        except DownloadError as exc:
            last_error = exc

        if attempt >= retries:
            break

        delay = retry_delay * (2 ** attempt)
        logger.warning(
            "%s 失败 (%s), %.1f 秒后重试 (%d/%d)",
            description,
            last_error,
            delay,
            attempt + 1,
            retries,
        )
        if delay > 0:
            time.sleep(delay)

    raise DownloadError(f"{description} 失败: {last_error}") from last_error


# ---------------------------------------------------------------------------
# 单文件下载
# ---------------------------------------------------------------------------

def _download_once(
    url: str,
    destination: Path,
    *,
    sha1: Optional[str],
    size: Optional[int],
    timeout: float,
    chunk_size: int,
    progress: Optional[ProgressCallback],
) -> Path:
    """执行一次完整的下载, 失败时清理临时文件。"""
    temp_path = destination.with_name(destination.name + ".part")
    request = _build_request(url)
    done = 0

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            total = size
            content_length = response.headers.get("Content-Length")
            if content_length and content_length.isdigit():
                total = int(content_length)

            _notify(progress, 0, total)

            with open(temp_path, "wb") as file_obj:
                while True:
                    chunk = response.read(chunk_size)
                    if not chunk:
                        break
                    file_obj.write(chunk)
                    done += len(chunk)
                    _notify(progress, done, total)

        if size is not None and done != size:
            raise DownloadError(
                f"文件大小不符: 期望 {size} 字节, 实际 {done} 字节"
            )

        if sha1 is not None:
            actual = sha1_of_file(temp_path)
            if actual != sha1.lower():
                raise DownloadError(
                    f"SHA1 校验失败: 期望 {sha1}, 实际 {actual}"
                )

        os.replace(temp_path, destination)
        if total is not None:
            _notify(progress, total, total)
        return destination

    except BaseException:
        try:
            temp_path.unlink()
        except OSError:
            pass
        raise


def download_file(
    url: str,
    destination: Union[str, Path],
    *,
    sha1: Optional[str] = None,
    size: Optional[int] = None,
    retries: int = DEFAULT_RETRIES,
    timeout: float = DEFAULT_TIMEOUT,
    retry_delay: float = DEFAULT_RETRY_DELAY,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    progress: Optional[ProgressCallback] = None,
    force: bool = False,
) -> Path:
    """下载 url 到 destination, 返回目标路径。

    Args:
        url: 下载地址。
        destination: 本地保存路径, 父目录会自动创建。
        sha1: 可选的 SHA1 校验值 (Minecraft 资源常用)。
        size: 可选的文件大小 (字节)。
        retries: 失败后的重试次数。
        timeout: 单次请求超时 (秒)。
        retry_delay: 首次重试等待时间, 之后指数递增。
        chunk_size: 每次读取的字节数。
        progress: 进度回调 ``(已下载, 总大小或 None)``。
        force: 为 True 时忽略已存在的文件, 强制重新下载。

    Raises:
        DownloadError: 重试耗尽或校验失败。
    """
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)

    if not force and _is_cached(destination, sha1, size):
        logger.info("文件已存在且校验通过, 跳过: %s", destination)
        return destination

    logger.info("开始下载: %s -> %s", url, destination)

    def operation() -> Path:
        return _download_once(
            url,
            destination,
            sha1=sha1,
            size=size,
            timeout=timeout,
            chunk_size=chunk_size,
            progress=progress,
        )

    path = _run_with_retries(
        operation,
        retries=retries,
        retry_delay=retry_delay,
        description=f"下载 {url}",
    )
    logger.info("下载完成: %s", destination)
    return path


# ---------------------------------------------------------------------------
# 批量下载
# ---------------------------------------------------------------------------

def download_many(
    tasks: Sequence[DownloadTask],
    *,
    max_workers: int = DEFAULT_MAX_WORKERS,
    retries: int = DEFAULT_RETRIES,
    timeout: float = DEFAULT_TIMEOUT,
    retry_delay: float = DEFAULT_RETRY_DELAY,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    force: bool = False,
    on_complete: Optional[Callable[[DownloadResult], None]] = None,
) -> List[DownloadResult]:
    """并发下载多个文件, 返回与输入顺序一致的结果列表。

    单个任务失败不会中断其他任务, 失败信息记录在
    :class:`DownloadResult.error` 中。
    """
    task_list = list(tasks)
    if not task_list:
        return []

    results: List[Optional[DownloadResult]] = [None] * len(task_list)

    def run_one(task: DownloadTask) -> DownloadResult:
        try:
            path = download_file(
                task.url,
                task.destination,
                sha1=task.sha1,
                size=task.size,
                retries=retries,
                timeout=timeout,
                retry_delay=retry_delay,
                chunk_size=chunk_size,
                force=force,
            )
            return DownloadResult(task=task, path=path)
        except Exception as exc:
            logger.error("下载失败: %s (%s)", task.url, exc)
            return DownloadResult(task=task, path=None, error=exc)

    workers = max(1, min(max_workers, len(task_list)))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        future_to_index = {
            executor.submit(run_one, task): index
            for index, task in enumerate(task_list)
        }
        for future in as_completed(future_to_index):
            index = future_to_index[future]
            result = future.result()
            results[index] = result

            if on_complete is not None:
                try:
                    on_complete(result)
                except Exception:
                    logger.exception("批量下载完成回调执行失败")

    return [result for result in results if result is not None]


# ---------------------------------------------------------------------------
# JSON 获取
# ---------------------------------------------------------------------------

def fetch_json(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    retries: int = DEFAULT_RETRIES,
    retry_delay: float = DEFAULT_RETRY_DELAY,
) -> Any:
    """获取并解析远程 JSON (如 Minecraft 版本清单)。"""

    def operation() -> Any:
        request = _build_request(url, accept="application/json")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            charset = response.headers.get_content_charset() or "utf-8"
            payload = response.read().decode(charset, errors="replace")
        try:
            return json.loads(payload)
        except json.JSONDecodeError as exc:
            raise DownloadError(f"JSON 解析失败: {url}") from exc

    return _run_with_retries(
        operation,
        retries=retries,
        retry_delay=retry_delay,
        description=f"获取 JSON {url}",
    )
