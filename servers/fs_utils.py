#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""三个 MCP 服务器（openstd / ccsn / cfsa）共用的文件落盘工具，纯标准库。

解决的问题（Windows 上常见）：

    PermissionError: [WinError 32] 另一个程序正在使用此文件，进程无法访问。:
    'xxx.pdf.part' -> 'xxx.pdf'

下载流程是「写临时文件 .part -> os.replace 改名为目标文件」。Windows 上，
临时文件句柄未及时关闭、HTTP 响应连接未释放、或两个并发下载请求用了同一个
.part 文件名，都会让 rename 撞上「文件被占用」。本模块提供：

    unique_part_path     每个下载请求独立的临时文件名（pid + 线程 + 随机串）
    flush_and_fsync      关闭前 flush + fsync，确保数据完整、句柄可释放
    replace_with_retry   os.replace 撞占用时指数退避重试，最终抛友好的 OSError
    close_quietly        安静地关闭对象（HTTP 响应等），吞掉异常
    remove_quietly       尽力删除临时文件，失败不抛（清理失败不能掩盖真实错误）
    cleanup_stale_parts  手动清理陈旧 .part（不在服务器主流程中自动调用）

服务器与测试都按「同目录导入」使用：``from fs_utils import ...``。
"""

import os
import threading
import time
import uuid
from pathlib import Path

__all__ = [
    "DEFAULT_REPLACE_ATTEMPTS",
    "DEFAULT_RETRY_BASE_DELAY",
    "FileBusyError",
    "cleanup_stale_parts",
    "close_quietly",
    "flush_and_fsync",
    "remove_quietly",
    "replace_with_retry",
    "unique_part_path",
]

# 默认总尝试次数与首次重试等待秒数；之后按 2 的指数增长，单次上限 1 秒。
DEFAULT_REPLACE_ATTEMPTS = 8
DEFAULT_RETRY_BASE_DELAY = 0.2


class FileBusyError(OSError):
    """rename/落盘目标被占用且重试耗尽（Windows 上多为 WinError 32/5/33）。

    继承 OSError，调用方（MCP 服务器）捕获后转成 SiteError 友好提示。
    属性：tmp（临时路径）、dest（目标路径）、attempts（尝试次数）、
    last_error（最后一次的原始 OSError，便于排查 winerror/errno）。
    """

    def __init__(self, tmp, dest, attempts, last_error=None):
        self.tmp = Path(tmp)
        self.dest = Path(dest)
        self.attempts = max(1, int(attempts))
        self.last_error = last_error
        super().__init__(
            "目标文件被其他程序占用，已重试 %d 次仍失败：%s；原始错误：%s；请稍后重试"
            % (self.attempts, self.dest, _describe_oserror(last_error))
        )


def _describe_oserror(exc):
    """把原始 OSError 压成一行原因（优先 Windows winerror，其次 errno）。"""
    if exc is None:
        return "未知"
    winerror = getattr(exc, "winerror", None)
    errno_value = getattr(exc, "errno", None)
    if winerror is not None:
        return "%s: WinError %s" % (type(exc).__name__, winerror)
    if errno_value is not None:
        return "%s: errno %s" % (type(exc).__name__, errno_value)
    return "%s: %s" % (type(exc).__name__, exc)


def unique_part_path(dest):
    """返回同目录内唯一的 ``.part`` 临时路径。

    形式：``<目标文件名>.<pid>.<线程id>.<随机8位>.part``，避免两个并发下载
    请求（或多个进程）争用同一个 .part 文件名。
    """
    dest = Path(dest)
    suffix = ".%d.%d.%s.part" % (
        os.getpid(),
        threading.get_ident(),
        uuid.uuid4().hex[:8],
    )
    return dest.with_name(dest.name + suffix)


def flush_and_fsync(handle):
    """在关闭前把缓冲刷入磁盘并 fsync。

    必须在 with 块内、handle 关闭之前调用；这样 rename 时数据已完整，
    也不依赖 GC 释放句柄。fsync 在个别文件系统/伪句柄上不被支持时静默降级。
    """
    handle.flush()
    fileno = getattr(handle, "fileno", None)
    if fileno is None:
        return
    try:
        os.fsync(fileno())
    except (OSError, ValueError):
        pass


def replace_with_retry(tmp, dest, *, attempts=DEFAULT_REPLACE_ATTEMPTS, base_delay=DEFAULT_RETRY_BASE_DELAY):
    """把 ``tmp`` 改名为 ``dest``；撞「文件被占用」时退避重试。

    ``attempts`` 为总尝试次数（默认 8），``base_delay`` 为首次重试等待秒数
    （默认 0.2），第 i 次失败后等待 ``min(1.0, base_delay * 2 ** i)`` 秒。
    捕获所有 OSError（含 PermissionError 与 WinError 32/5/33），重试耗尽后
    抛 FileBusyError（OSError 子类，消息含目标路径与“占用/重试”字样）。

    成功后 tmp 已不存在（os.replace 为原子替换）。
    """
    tmp = Path(tmp)
    dest = Path(dest)
    tries = max(1, int(attempts))
    delay = max(0.0, float(base_delay))
    last_error = None
    for index in range(tries):
        try:
            os.replace(tmp, dest)
            return
        except OSError as exc:  # PermissionError / WinError 32、5、33 等
            last_error = exc
            if index + 1 < tries:
                time.sleep(min(1.0, delay * (2 ** index)))
    raise FileBusyError(tmp, dest, tries, last_error) from last_error


def close_quietly(obj):
    """关闭对象并吞掉所有异常，用于 HTTP 响应/文件句柄的 finally 清理。

    ``None`` 或没有 ``close()`` 的对象直接跳过。
    """
    if obj is None:
        return
    try:
        obj.close()
    except Exception:
        pass


def remove_quietly(path):
    """尽力删除文件；返回是否已删除。不存在/被占用都返回 False，绝不抛异常。"""
    try:
        Path(path).unlink()
        return True
    except OSError:
        return False


def cleanup_stale_parts(directory, older_than_seconds=3600):
    """清理目录下陈旧的 ``*.part`` 文件，返回删除数量。

    只删修改时间早于 ``older_than_seconds``（默认 1 小时）的 .part；正在写入的
    临时文件 mtime 是当前时间，不会被误删。供手动/运维清理使用，服务器主流程
    **不**自动调用（每个下载请求自己清理本次 tmp）。
    """
    directory = Path(directory)
    if not directory.is_dir():
        return 0
    try:
        entries = list(directory.glob("*.part"))
    except OSError:
        return 0
    now = time.time()
    removed = 0
    for path in entries:
        try:
            if not path.is_file():
                continue
            if now - path.stat().st_mtime < older_than_seconds:
                continue
            if remove_quietly(path):
                removed += 1
        except OSError:
            continue
    return removed
