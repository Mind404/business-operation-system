# -*- coding: utf-8 -*-
"""Windows 便携版启动外壳：把启动异常写入日志，避免黑窗口一闪而过。"""
import os
import runpy
import sys
import traceback
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(BASE, "启动日志.txt")
os.chdir(BASE)
sys.path.insert(0, BASE)


class _Tee:
    """把控制台输出同时写入启动日志，崩溃后仍能看到最后一条输出。"""

    def __init__(self, stream, log_file):
        self.stream = stream
        self.log_file = log_file

    def write(self, text):
        try:
            self.stream.write(text)
        except Exception:
            pass
        try:
            self.log_file.write(text)
            self.log_file.flush()
        except Exception:
            pass
        return text

    def flush(self):
        try:
            self.stream.flush()
        except Exception:
            pass
        try:
            self.log_file.flush()
        except Exception:
            pass


def _write_header(log_file):
    log_file.write("\n===== %s =====\n" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    log_file.write("cwd=%s\n" % BASE)
    log_file.write("python=%s\n" % sys.version.replace("\n", " "))
    log_file.write("executable=%s\n" % sys.executable)
    log_file.flush()


def main():
    log_file = open(LOG, "w", encoding="utf-8")
    _write_header(log_file)
    sys.stdout = _Tee(sys.__stdout__, log_file)
    sys.stderr = _Tee(sys.__stderr__, log_file)
    try:
        runpy.run_path(os.path.join(BASE, "app.py"), run_name="__main__")
    except SystemExit as exc:
        code = exc.code
        if code not in (0, None):
            text = traceback.format_exc()
            sys.stdout.write("\n[启动退出] SystemExit=%r\n%s\n" % (code, text))
            try:
                input("启动异常，按回车键关闭窗口...")
            except Exception:
                pass
        raise
    except BaseException:
        text = traceback.format_exc()
        sys.stdout.write("\n[启动失败] 详细日志：%s\n%s\n" % (LOG, text))
        try:
            input("启动失败，按回车键关闭窗口...")
        except Exception:
            pass
        sys.exit(1)
    finally:
        try:
            log_file.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
