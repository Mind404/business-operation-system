"""经典版独立服务入口。

Windows 便携包使用 embeddable Python，`python311._pth` 会开启 isolated 模式，
环境变量 PYTHONPATH 不生效。因此这里显式把 classic/vendor 放到 sys.path，
再启动 uvicorn，保证便携包内无需额外安装依赖。
"""
import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
VENDOR = os.path.abspath(os.path.join(HERE, "..", "vendor"))

# embeddable Python 的 _pth 也会忽略脚本所在目录，显式补回后端目录。
if HERE not in sys.path:
    sys.path.insert(0, HERE)
if os.name == "nt" and os.path.isdir(VENDOR):
    sys.path.insert(0, VENDOR)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()

    import uvicorn

    uvicorn.run("main:app", host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
