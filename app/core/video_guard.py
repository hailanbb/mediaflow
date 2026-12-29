"""所有版本、所有大小、任意后缀的原件都受保护。没有按文件名放行的例外。"""
from __future__ import annotations

import ctypes
import errno
import logging
import os
import sys
from typing import NoReturn


class VideoProtected(RuntimeError):
    """业务拒绝，禁止交由其他清理器重试。"""


def refuse(operation: str) -> NoReturn:
    logging.getLogger("mediaflow.protection").warning("VIDEO_PROTECTED %s", operation)
    raise VideoProtected(f"视频保护已拦截 {operation}。无法保证保留原件且不覆盖目标，已停止此步骤。")


def move_no_replace(src: str, dst: str) -> None:
    """仅允许同卷原子改名。EXDEV/EEXIST 一律失败，绝不退回 shutil.move。"""
    if not src or not dst or os.path.islink(src):
        refuse("无法验证的移动")
    if os.name == "nt":
        os.rename(src, dst)  # Windows os.rename 对已存在的目标抛 FileExistsError
    elif sys.platform == "linux":
        fn = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
        if fn is None:
            refuse("存储不支持原子改名")
        if fn(-100, os.fsencode(src), -100, os.fsencode(dst), 1):
            err = ctypes.get_errno() or errno.EIO
            raise OSError(err, os.strerror(err))
    else:
        refuse("缺少原子防覆盖能力")
