# -*- coding: utf-8 -*-
"""发布前把 Windows 批处理统一成 CRLF 换行。

Windows cmd.exe 对只有 LF 的 .bat 解析不稳定，遇到中文 echo、括号块和引号时
会把后续行拼进当前命令，表现为双击后窗口一闪而过。本脚本幂等，可重复执行。
"""
import sys
from pathlib import Path

ROOTS = [Path("app"), Path("packaging"), Path(".")]
EXTS = {".bat", ".cmd"}


def read_text(path: Path) -> str:
    data = path.read_bytes()
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
    for enc in ("utf-8", "gbk"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    raise SystemExit("无法识别编码: %s" % path)


def normalize(path: Path) -> bool:
    text = read_text(path).replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if lines and lines[0].strip().lower() == "@echo off":
        has_chcp = any(line.strip().lower().startswith("chcp ") for line in lines[:6])
        if not has_chcp:
            lines.insert(1, "chcp 65001 >nul 2>&1")
    text = "\n".join(lines)
    text = text.replace("chcp 65001 >nul", "chcp 65001 >nul 2>&1")
    text = text.replace("chcp 65001 >nul 2>&1 2>&1", "chcp 65001 >nul 2>&1")
    data = text.rstrip("\n").replace("\n", "\r\n").encode("utf-8") + b"\r\n"
    if data != path.read_bytes():
        path.write_bytes(data)
        return True
    return False


def main():
    seen = set()
    changed = []
    for root in ROOTS:
        if not root.exists():
            continue
        for path in root.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in EXTS:
                continue
            resolved = path.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            if normalize(path):
                changed.append(str(path))
    for name in changed:
        print("CRLF fixed:", name)
    print("checked=%d changed=%d" % (len(seen), len(changed)))
    for path in seen:
        data = Path(path).read_bytes()
        if data.count(b"\n") != data.count(b"\r\n"):
            raise SystemExit("仍有非 CRLF 换行: %s" % path)
        if data.startswith(b"\xef\xbb\xbf"):
            raise SystemExit("仍有 UTF-8 BOM: %s" % path)


if __name__ == "__main__":
    main()
