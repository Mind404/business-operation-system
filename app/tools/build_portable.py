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

EXCLUDE_DIRS = {'__pycache__', 'backups', '.git', 'release_archive',
                'dept_testing_uploads', 'quality_testing_uploads'}
ZIP_EXCLUDE_DIRS = {'__pycache__', 'backups', '.git', 'release_archive'}
EXCLUDE_NAMES = {'secret.key', 'https_启动日志.txt', 'business.db',
                 'dept_testing_migration_v22.json'}
EXCLUDE_SUFFIX = ('.pyc', '.db-wal', '.db-shm', '.log')


def ignore_app(_dir, names):
    skip = set()
    for n in names:
        if n in EXCLUDE_DIRS or n in EXCLUDE_NAMES:
            skip.add(n)
        elif n.startswith('_orphan_backup_'):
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
    # 演示包必须把演示库里全部业务 DB 一起带上，避免出现菜单在、数据空的半套演示。
    src_data = os.path.join(demo_src, 'data')
    has_legacy_qt = os.path.isfile(os.path.join(src_data, 'quality_testing.db'))
    if os.path.isdir(src_data):
        for name in sorted(os.listdir(src_data)):
            p = os.path.join(src_data, name)
            if os.path.isfile(p) and name.endswith('.db'):
                # data/business.db 只是历史遗留的 0 字节占位，带上会在启动时被当孤岛库移走
                if name == 'business.db':
                    continue
                # 有旧 quality_testing.db 时故意不带已迁移的 dept_testing.db，
                # 让新环境首次启动真正走 schema 22 迁移，并生成迁移报告。
                if name == 'dept_testing.db' and has_legacy_qt:
                    continue
                shutil.copy2(p, os.path.join(data_dir, name))
    # 升级包同时带旧/新两套附件目录：旧目录由启动迁移复制到新 id，不能漏。
    # 有旧目录时不带新目录，避免把上一次测试环境里的新目录一起打进升级包。
    has_legacy_up = os.path.isdir(os.path.join(src_data, 'quality_testing_uploads'))
    for up_name in ('dept_testing_uploads', 'quality_testing_uploads'):
        if up_name == 'dept_testing_uploads' and has_legacy_up:
            continue
        up = os.path.join(src_data, up_name)
        if os.path.isdir(up):
            shutil.copytree(up, os.path.join(app_dir, 'data', up_name), dirs_exist_ok=True)


def copy_converter(root, app_src):
    """把 V13 转换器、批处理入口和速查说明放进便携包 scripts/。"""
    repo_root = os.path.dirname(os.path.abspath(app_src))
    names = ('convert_v13_wbs_users.py', '转换V13数据.bat', 'V13数据转换说明.txt')
    dst_dir = os.path.join(root, 'scripts')
    for n in names:
        src = os.path.join(repo_root, 'scripts', n)
        if os.path.isfile(src):
            os.makedirs(dst_dir, exist_ok=True)
            shutil.copy2(src, os.path.join(dst_dir, n))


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


def remove_plugins(app_dir, plugin_ids):
    """从产物中物理移除指定插件及其独立库/附件，避免纯净包再出现参考入口。"""
    for pid in plugin_ids:
        if not pid:
            continue
        shutil.rmtree(os.path.join(app_dir, 'plugins', pid), ignore_errors=True)
        for rel in ('data/%s.db' % pid, 'data/%s_uploads' % pid, 'uploads/%s' % pid):
            p = os.path.join(app_dir, rel)
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)
            elif os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


def readme(version, demo, excluded=()):
    classic_line = ('6. 纯净包已移除部门测试经典版参考插件 quality_testing_classic。'
                    if 'quality_testing_classic' in excluded else
                    '6. 经典版 quality_testing_classic 编号、入口和数据保持不变。')
    lines = [
        '业务高效运转系统 v%s' % version,
        '=' * 56,
        '',
        '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
        '【停止】双击 停止系统.bat',
        '【默认账号】admin / admin123（首次登录后请改密）',
        '',
        '【本版变化 v%s】' % version,
        '',
        '1. 新增全局页面状态保持：筛选、查询、分页等整页刷新后自动回到原滚动位置，不再“点一下跳回顶部”。',
        '2. 从需求详情点“返回”时保留原列表的筛选条件、分页和滚动位置；上一页与返回目标同路径时优先回到上一页完整地址。',
        '3. 需求工单 return_to 放行需求列表、需求总览、WBS、部门测试等站内业务页，同时继续拦截外部跳转和路径穿越。',
        '4. WBS 项目/版本交付页的需求单号补上下文，返回时可回到原项目页；插件顶栏“返回平台”优先回到进入插件前的页面。',
        '5. 全局稳定滚动条槽位，左侧导航切换改为瞬时定位，减少弹层和换页时的横向/纵向抖动。',
        '6. 安装包内保留 V13 数据转换器，见 scripts\\V13数据转换说明.txt。',
        '7. 平台版本升至 v%s。' % version,
        '',
        '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                          '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
        '【备份】定期复制 app 下的 business.db 与 data 目录。',
        '',
    ]
    return '\n'.join(lines)


def make_zip(root, zip_path):
    with zipfile.ZipFile(zip_path, 'w', zipfile.ZIP_DEFLATED, compresslevel=9,
                         strict_timestamps=False) as z:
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
    ap.add_argument('--exclude-plugins', default='',
                    help='逗号分隔的插件 id，从产物中物理移除（如 quality_testing_classic）')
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
    copy_converter(root, args.app)
    excluded = [x.strip() for x in args.exclude_plugins.split(',') if x.strip()]
    remove_plugins(app_dir, excluded)

    demo = bool(args.demo_src)
    if demo:
        copy_demo(args.demo_src, app_dir)
        zip_name = name + '-含演示数据.zip'
    else:
        zip_name = name + '-Windows便携版.zip'

    with open(os.path.join(root, '0-先看这个.txt'), 'w', encoding='utf-8-sig') as f:
        f.write(readme(args.version, demo, excluded))

    zip_path = os.path.join(os.path.abspath(args.out), zip_name)
    if os.path.exists(zip_path):
        os.remove(zip_path)
    make_zip(root, zip_path)
    print(zip_path)
    print(os.path.getsize(zip_path))


if __name__ == '__main__':
    main()
