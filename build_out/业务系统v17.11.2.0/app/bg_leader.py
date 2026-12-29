# -*- coding: utf-8 -*-
"""后台任务单实例锁（v17.9.49.0）

多进程部署时，每个工作进程都会执行插件初始化，旧实现因此同一台机器上同时跑着
2~4 份「资料中心 60 秒扫描 + 10 分钟打包」「邮件队列 60 秒扫描」「审批超时监控」。
它们互相抢 SQLite 写锁和磁盘 IO，用户侧看到的就是「隔一会儿整站卡一两秒」。

这里用一把进程级文件锁（POSIX flock / Windows msvcrt.locking）保证：
同一台机器、同一个任务名，只有一个进程真正在跑后台循环；进程退出锁自动释放，
下一个进程接手。拿不到锁就静默跳过，不影响任何前台功能。
"""
import os

_LOCKS = {}
_HANDLES = []


def _lock_dir():
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'locks')


def acquire(name):
    """尝试成为该后台任务的唯一执行者。返回 True 表示本进程拿到了锁。"""
    if name in _LOCKS:
        return _LOCKS[name]
    path = None
    try:
        root = _lock_dir()
        os.makedirs(root, exist_ok=True)
        path = os.path.join(root, name + '.lock')
        f = open(path, 'a+b')
    except Exception as e:
        # 目录不可写（只读盘/权限问题）时不阻塞业务：退化为每个进程各跑一份。
        print('[后台任务] %s 加锁失败（%s），本进程按单实例模式继续' % (name, e), flush=True)
        _LOCKS[name] = True
        return True
    try:
        if os.name == 'nt':
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        try:
            f.close()
        except Exception:
            pass
        _LOCKS[name] = False
        return False
    _LOCKS[name] = True
    _HANDLES.append(f)
    return True
