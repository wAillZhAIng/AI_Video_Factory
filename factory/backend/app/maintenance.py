"""A process-lifetime shared lease against offline history maintenance."""
import fcntl
import os
from pathlib import Path
import stat


def runtime_lease(database_url):
    runtime = Path(database_url.removeprefix('sqlite:///')).absolute().parent
    runtime.mkdir(parents=True, exist_ok=True)
    directory = os.open(runtime, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open('maintenance.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('维护锁必须是独立普通文件')
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('工作台正在维护，未初始化数据库或启动后端') from None
        return os.fdopen(fd, 'r+')
    except BaseException:
        os.close(fd)
        raise
