# -*- coding: utf-8 -*-
"""启动/复用经典版 FastAPI 子进程。

放在子进程而不是平台进程内，避免旧项目的 database/models/security 等通用模块名
与平台模块冲突，也避免 uvicorn 事件循环和 Flask 抢主线程。
"""
import atexit
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

from . import settings

BASE_DIR = Path(__file__).resolve().parent
CLASSIC_DIR = BASE_DIR / "classic"
BACKEND_DIR = CLASSIC_DIR / "backend"
VENDOR_DIR = CLASSIC_DIR / "vendor"
RUNTIME_DIR = CLASSIC_DIR / "data"
# 运行期库放平台 data 顶层、附件放平台 uploads 顶层，跟随平台备份；插件目录只保留日志和运行态
DATA_DIR = BASE_DIR.parents[1] / "data"
DB_PATH = DATA_DIR / "quality_testing_classic.db"
UPLOAD_DIR = BASE_DIR.parents[1] / "uploads" / "quality_testing_classic"
LOG_PATH = RUNTIME_DIR / "classic-server.log"
RUNTIME_PATH = RUNTIME_DIR / "classic-runtime.json"

_lock = threading.Lock()
_proc = None
_pid = None
_port = None


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection((settings.HOST, port), timeout=0.35):
            return True
    except OSError:
        return False


def _classic_info(port: int):
    """返回本经典版实例信息；端口不是本平台库的经典版时返回 None。"""
    try:
        with urllib.request.urlopen(
                f"http://{settings.HOST}:{port}/api/health", timeout=1.5) as r:
            info = json.loads(r.read(4096).decode("utf-8", "ignore"))
        if (info.get("app") == "quality_testing_classic"
                and os.path.abspath(str(info.get("db") or ""))
                == os.path.abspath(str(DB_PATH))):
            return info
    except Exception:
        pass
    return None


def _is_classic(port: int) -> bool:
    return _classic_info(port) is not None


def _remember(port: int):
    try:
        RUNTIME_PATH.write_text(json.dumps({"port": port, "pid": _pid or 0}),
                                encoding="utf-8")
    except Exception:
        pass


def _pick_port() -> int:
    for port in range(settings.BASE_PORT, settings.BASE_PORT + settings.PORT_RANGE):
        if not _port_open(port):
            return port
    raise RuntimeError("经典版端口 8010-8021 均被占用")


def _pythonpath() -> str:
    parts = [str(BACKEND_DIR)]
    if os.name == "nt" and VENDOR_DIR.is_dir():
        parts.append(str(VENDOR_DIR))
    old = os.environ.get("PYTHONPATH", "")
    if old:
        parts.append(old)
    return os.pathsep.join(parts)


def _log_tail(lines: int = 12) -> str:
    try:
        text = LOG_PATH.read_text(encoding="utf-8", errors="ignore").splitlines()
        return "\n".join(text[-lines:])
    except Exception:
        return ""


def ensure_started(timeout: float = 25.0) -> int:
    """返回可用端口；已在运行则直接复用。"""
    global _proc, _pid, _port
    with _lock:
        # 平台热重载/重启后子进程可能还在：只复用确认是本经典版的端口
        if _port and _port_open(_port) and _is_classic(_port):
            return _port
        try:
            saved = json.loads(RUNTIME_PATH.read_text(encoding="utf-8"))
            saved_port = int(saved.get("port") or 0)
            info = _classic_info(saved_port) if saved_port else None
            # pid 必须与端口上实例自报的一致，避免杀掉被系统复用的旧 pid
            if info and int(info.get("pid") or 0) == int(saved.get("pid") or 0):
                _port = saved_port
                _pid = int(info.get("pid") or 0)
                _proc = None
                return saved_port
        except Exception:
            pass

        DATA_DIR.mkdir(parents=True, exist_ok=True)
        RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
        port = _pick_port()
        env = os.environ.copy()
        env["QT_CLASSIC_DB"] = str(DB_PATH)
        env["QT_CLASSIC_DATA_DIR"] = str(UPLOAD_DIR)
        env["QT_CLASSIC_UPLOAD_DIR"] = str(UPLOAD_DIR)
        env["PYTHONPATH"] = _pythonpath()
        env["PYTHONUNBUFFERED"] = "1"
        # 便携包是 embeddable Python（isolated 模式），-m uvicorn 不会读取
        # PYTHONPATH；统一走 run_server.py，由它显式注入 vendor 后再启动。
        cmd = [sys.executable, str(BACKEND_DIR / "run_server.py"),
               "--host", settings.HOST, "--port", str(port)]
        log = open(LOG_PATH, "a", encoding="utf-8", buffering=1)
        kwargs = {"cwd": str(BACKEND_DIR), "env": env,
                  "stdout": log, "stderr": subprocess.STDOUT}
        if os.name == "nt":
            kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW
        _proc = subprocess.Popen(cmd, **kwargs)
        _pid = _proc.pid
        _port = port
        _remember(port)
        deadline = time.time() + timeout
        while time.time() < deadline:
            if _port_open(port):
                return port
            if _proc.poll() is not None:
                raise RuntimeError("经典版启动失败：\n" + (_log_tail() or "无日志"))
            time.sleep(0.35)
        raise RuntimeError("经典版启动超时（25 秒）：\n" + (_log_tail() or "无日志"))


def current_port():
    return _port


def stop():
    global _proc, _pid, _port
    with _lock:
        port = _port
        if _proc and _proc.poll() is None:
            try:
                _proc.terminate()
                _proc.wait(timeout=5)
            except Exception:
                try:
                    _proc.kill()
                except Exception:
                    pass
        elif _pid:
            # 平台重启后复用的子进程没有 Popen 句柄，按自报 pid 结束，防止重复拉进程/双写
            try:
                os.kill(_pid, signal.SIGTERM)
            except Exception:
                pass
            deadline = time.time() + 5
            while time.time() < deadline and port and _port_open(port):
                time.sleep(0.2)
        _proc = None
        _pid = None
        _port = None
        try:
            RUNTIME_PATH.unlink()
        except Exception:
            pass


atexit.register(stop)
