# -*- coding: utf-8 -*-
"""Windows 便携版启动外壳：把启动异常写入日志，避免黑窗口一闪而过。"""
import os
import runpy
import sys
import traceback
from datetime import datetime

BASE = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(BASE, "启动错误.log")
os.chdir(BASE)
sys.path.insert(0, BASE)

try:
    runpy.run_path(os.path.join(BASE, "app.py"), run_name="__main__")
except SystemExit:
    raise
except BaseException:
    text = traceback.format_exc()
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write("\n===== %s =====\n%s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), text))
    except Exception:
        pass
    print("\n[启动失败] 已写入日志：%s" % LOG, flush=True)
    print(text, flush=True)
    try:
        input("按回车键关闭窗口...")
    except Exception:
        pass
    sys.exit(1)
