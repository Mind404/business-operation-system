# -*- coding: utf-8 -*-
"""资料中心后台采集线程。

启动全量，之后每 60 秒增量；每 10 分钟补生成待评审版本资料包。
不监听旧插件上传事件，避免改旧代码。
"""
import os
import threading
import time
import traceback

from .db import ensure_schema, upsert_scan_state
from .sources import scan_all
from .bundle import auto_pending

_LOCK = threading.Lock()
_STARTED = False


def start_worker(app):
    global _STARTED
    if os.environ.get('FILE_CENTER_DISABLE_WORKER') == '1':
        return
    if app.config.get('FILE_CENTER_DISABLE_WORKER'):
        return
    # v17.9.49.0：多进程时只有拿到单实例锁的那个进程扫描，避免 2~4 份同时遍历附件抢写锁
    try:
        import bg_leader
        if not bg_leader.acquire('file_center_worker'):
            return
    except Exception:
        pass
    with _LOCK:
        if _STARTED:
            return
        _STARTED = True
    t = threading.Thread(target=_loop, args=(app,), name='file-center-worker', daemon=True)
    t.start()


def _loop(app):
    with app.app_context():
        try:
            ensure_schema()
            scan_all()
            auto_pending()
        except Exception:
            upsert_scan_state('worker', 'error', traceback.format_exc(limit=3))
        ticks = 0
        while True:
            time.sleep(60)
            ticks += 1
            try:
                scan_all()
            except Exception:
                upsert_scan_state('worker', 'error', traceback.format_exc(limit=3))
            if ticks % 10 == 0:
                try:
                    auto_pending()
                except Exception:
                    upsert_scan_state('worker', 'error', traceback.format_exc(limit=3))
