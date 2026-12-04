# -*- coding: utf-8 -*-
"""生成 v17.1 Windows 便携版纯净包 / 演示包。

用法（在仓库 app 目录）：
    python tools/build_portable.py \
      --base /path/业务系统v17.0.0.0 \
      --version 17.3.0.0 \
      --out /path/dist \
      --demo-src /path/演示库目录

纯净包默认不含任何 .db / secret.key / backups / 开发日志 / 旧版本 zip。
"""
import argparse
import os
import shutil
import zipfile

EXCLUDE_DIRS = {'__pycache__', 'backups', '.git', 'release_archive', 'quality_testing_uploads'}
ZIP_EXCLUDE_DIRS = {'__pycache__', 'backups', '.git', 'release_archive'}
EXCLUDE_NAMES = {'secret.key', 'https_启动日志.txt', 'business.db'}
EXCLUDE_SUFFIX = ('.pyc', '.db-wal', '.db-shm', '.log')


def ignore_app(_dir, names):
    skip = set()
    for n in names:
        if n in EXCLUDE_DIRS or n in EXCLUDE_NAMES:
            skip.add(n)
        elif n.endswith('.db') or n.endswith(EXCLUDE_SUFFIX) or n.startswith('version_plan-') and n.endswith('.zip'):
            skip.add(n)
    return skip


def copy_base(base, out):
    def ignore_base(_dir, names):
        return {n for n in names if n in {'app', 'backups'} or n.endswith('.log')}
    shutil.copytree(base, out, ignore=ignore_base, dirs_exist_ok=True)


def copy_app(src, dst):
    shutil.copytree(src, dst, ignore=ignore_app, dirs_exist_ok=True)


def copy_demo(demo_src, app_dir):
    for name in ('business.db',):
        p = os.path.join(demo_src, name)
        if not os.path.isfile(p):
            raise SystemExit('演示库缺少 %s' % p)
        shutil.copy2(p, os.path.join(app_dir, name))
    data_dir = os.path.join(app_dir, 'data')
    os.makedirs(data_dir, exist_ok=True)
    for name in ('demand_order.db', 'version_plan.db', 'quality_testing.db', 'univer_sheet.db'):
        p = os.path.join(demo_src, 'data', name)
        if os.path.isfile(p):
            shutil.copy2(p, os.path.join(data_dir, name))
    up = os.path.join(demo_src, 'data', 'quality_testing_uploads')
    if os.path.isdir(up):
        shutil.copytree(up, os.path.join(app_dir, 'data', 'quality_testing_uploads'), dirs_exist_ok=True)


def write_launchers(root, version):
    start = r"""@echo off
chcp 65001 >nul
title 业务高效运转系统 v%s
cd /d "%%~dp0app"
if not exist "%%~dp0python\python.exe" (
    echo [错误] 未找到 python\python.exe，请完整解压 zip 后再运行。
    pause
    exit /b 1
)
echo ============================================================
echo   业务高效运转系统 v%s
echo   正在启动：http://127.0.0.1:5000
echo   默认账号：admin / admin123（首次登录后请改密）
echo   关闭本窗口即停止系统
echo ============================================================
"%%~dp0python\python.exe" app.py
echo.
echo 系统已停止。
pause
""" % (version, version)
    stop = """@echo off
chcp 65001 >nul
title 停止业务高效运转系统
echo 正在停止 app.py 进程...
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -match 'python' -and $_.CommandLine -like '*app.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
echo 已停止。
timeout /t 2 /nobreak >nul
"""
    # 注意：.bat 必须保存为“无 BOM 的 UTF-8 + CRLF”。
    # 带 BOM 时 cmd 会把 BOM 当成命令的一部分，首行 @echo off 失效，
    # 结果是双击启动后每条命令都被回显，控制台刷满 C:\...\> 前缀。
    for name in ('start.bat', '启动系统.bat'):
        with open(os.path.join(root, name), 'w', encoding='utf-8', newline='\r\n') as f:
            f.write(start)
    for name in ('stop.bat', '停止系统.bat'):
        with open(os.path.join(root, name), 'w', encoding='utf-8', newline='\r\n') as f:
            f.write(stop)


def readme(version, demo):
    lines = [
        '业务高效运转系统 v%s' % version,
        '=' * 56,
        '',
        '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
        '【停止】双击 停止系统.bat',
        '【默认账号】admin / admin123（首次登录后请改密）',
        '',
        '【本版变化】',
        '1. 部门测试补齐独立项目缺口：测试产物归档（任务/迭代级、多文件、打包下载）。',
        '2. 追溯矩阵：需求→测试点→用例→最近执行一条链看覆盖与缺口，可只看缺口并导出 Excel。',
        '3. 批量维护：需求/测试点/用例批量改字段、批量复制（含子对象）、批量移入回收站。',
        '4. 回收站彻底删除与一键清空；迭代/任务删除级联清理附件与产物，转测批次保留为已作废。',
        '5. 执行附件支持一次多文件、自动重命名、单附件删除；缺陷库/用例库分页，缺陷可批量处理与导出。',
        '6. 分析新增需求类型/模块/测试方法/用例类型/环境五类报表；迭代与任务报告可一键导出 Word。',
        '7. 新增使用反馈入口与处理页，可回复、关闭、转缺陷。',
        '8. 旧系统迁移补齐发布产物（含文件）与使用反馈；文件缺失会告警跳过，不写空记录。',
        '',
        '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                          '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
        '【备份】定期复制 app 下的 business.db 与 data 目录。',
        '',
    ]
    return '\n'.join(lines)


def make_zip(root, zip_path):
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in ZIP_EXCLUDE_DIRS]
            for f in filenames:
                if f.endswith('.pyc'):
                    continue
                full = os.path.join(dirpath, f)
                arc = os.path.join(os.path.basename(root), os.path.relpath(full, root))
                z.write(full, arc)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--base', required=True, help='上一版便携目录，提供 python/ 与启动脚本')
    ap.add_argument('--app', default=os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
    ap.add_argument('--version', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--demo-src', default='')
    args = ap.parse_args()

    name = '业务系统v%s' % args.version
    root = os.path.join(os.path.abspath(args.out), name)
    if os.path.exists(root):
        shutil.rmtree(root)
    copy_base(args.base, root)
    write_launchers(root, args.version)
    app_dir = os.path.join(root, 'app')
    if os.path.exists(app_dir):
        shutil.rmtree(app_dir)
    copy_app(args.app, app_dir)

    demo = bool(args.demo_src)
    if demo:
        copy_demo(args.demo_src, app_dir)
        zip_name = name + '-含演示数据.zip'
    else:
        zip_name = name + '-Windows便携版.zip'

    with open(os.path.join(root, '0-先看这个.txt'), 'w', encoding='utf-8-sig') as f:
        f.write(readme(args.version, demo))

    zip_path = os.path.join(os.path.abspath(args.out), zip_name)
    if os.path.exists(zip_path):
        os.remove(zip_path)
    make_zip(root, zip_path)
    print(zip_path)
    print(os.path.getsize(zip_path))


if __name__ == '__main__':
    main()
