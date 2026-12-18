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
                 'dept_testing_migration_v22.json', 'open_api_key.txt'}
EXCLUDE_SUFFIX = ('.pyc', '.db-wal', '.db-shm', '.log')


def ignore_app(_dir, names):
    skip = set()
    for n in names:
        if n in EXCLUDE_DIRS or n in EXCLUDE_NAMES:
            skip.add(n)
        elif n.startswith('_orphan_backup_'):
            skip.add(n)
        elif n.startswith('quality_testing_convert_report_') and n.endswith('.json'):
            skip.add(n)
        elif n.endswith('.whl') or n.endswith('.db') or n.endswith(EXCLUDE_SUFFIX) or (n.startswith('version_plan-') and n.endswith('.zip')):
            skip.add(n)
    return skip


def copy_base(base, out):
    def ignore_base(_dir, names):
        return {n for n in names if n in {'app', 'backups'} or n.endswith('.log') or n.endswith('.db')}
    shutil.copytree(base, out, ignore=ignore_base, dirs_exist_ok=True)


def copy_app(src, dst):
    shutil.copytree(src, dst, ignore=ignore_app, dirs_exist_ok=True)
    # 仓库根 README 是开发说明且版本号容易过期，交付包不再带，避免与“0-先看这个”冲突。
    p = os.path.join(dst, 'README.md')
    if os.path.exists(p):
        os.remove(p)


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
    if version == '17.9.28.0':
        return '\n'.join([
            '业务高效运转系统 v' + version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v' + version + '】',
            '',
            '1. 用例库不再按“公共用例 / 需求用例”分组，收成一张台账；用产品、关联需求、完整度等筛选区分。',
            '2. 修掉产品筛选串数据：选 SAM302 不会再混进未分产品的“--”用例；新增“未分产品”筛选项。',
            '3. 完整度判断改为“缺步骤 / 缺预期 / 缺步骤和预期”，可只看待补全、已完整或仅标题骨架；停用和已挂需求用例也按真实内容判断。',
            '4. 表格所有行都可勾选；新增“全选当前筛选结果”，单次最多处理 200 条，超出会提示缩小范围。',
            '5. 批量删除：已挂需求的用例允许删，但只有管理员 / 用例库维护人可操作；确认框会提示已挂需求和锁定数量，锁定用例跳过，删除进回收站可恢复。',
            '6. 批量关联需求只做“未挂 → 挂”；已挂需求、已锁定、已删除的用例跳过，不静默换绑。',
            '7. 用例列表改为数据库分页和统计，不再把全库读进内存；2 万条用例首屏服务端约 120~150ms。',
            '8. 测试方案选用例不再只显示 80 条：支持先按关键字搜候选，候选上限 300 条，超出会提示缩小范围。',
            '9. 用例库行操作改成紧凑文字入口，1440 宽度下不再把行高撑到 90px；锁定用例只显示“已锁定”。',
            '10. 空状态按筛选条件区分，并给“清空筛选”入口，不再把“筛选无结果”误说成“还没有用例”。',
            '',
            '【数据】' + ('含脱敏演示数据，可直接登录体验。' if demo else '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
            '【升级提醒】本版只给用例表补产品/状态索引，不改表结构；升级前仍建议先备份 app/business.db 与 app/data 目录。',
            '',
        ])

    if version == '17.9.27.0':
        return '\n'.join([
            '业务高效运转系统 v' + version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v' + version + '】',
            '',
            '1. 项目负责人从“直接导入需求”导入的任务立即生效，不再等管理员审批；候选仍只包含“方案已定/交付中”且尚未排版本的需求，默认按本项目产品筛选，也可切换产品。',
            '2. WBS 项目详情工具栏新增“操作记录”抽屉：按项目显示工作台已有的 WBS 操作记录，不另建一套台账；支持搜索、定位任务和导出 CSV。',
            '3. 项目操作记录只补 project_id / task_id 归属；旧记录不按文本猜项目，历史动态仍保留在工作台“最近动态”。',
            '4. 父任务自动汇总不进项目抽屉，避免刷屏；负责人直接导入会写清“项目负责人直接导入（免审批）”、批次和需求单号。',
            '5. 负责人直接导入与操作记录同事务：记录写不进去就整批回滚，不会出现任务生效但没记上。',
            '6. 重复导入已在本项目的需求时提示“没有新增”，不新增任务，也不写“新增 0”的假记录。',
            '7. 保留 v17.9.26.0 的 WBS 多级父任务分层配色、层级图例和负责人权限提示。',
            '',
            '【数据】' + ('含脱敏演示数据，可直接登录体验。' if demo else '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
            '【升级提醒】本版给 operation_logs 补 project_id / task_id 两列并建索引，旧库启动时自动迁移；不新增第二张项目记录表。升级前仍建议先备份 app/business.db 与 app/data 目录。',
            '',
        ])

    if version == '17.9.18.3':
        return '\n'.join([
            '业务高效运转系统 v' + version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v' + version + '】',
            '',
            '1. 修复“确认发布”报 int object is not subscriptable：已验收需求编号被误当需求字典取值；现在发布确认与需求自动关闭一次完成。',
            '2. 保留 v17.9.18.2 的七项修复：转测会签首次反馈、审批状态映射与页内确认、工作台接测通知、批量保存、测试范围方案回读、有条件通过风险说明、发布异常兜底。',
            '3. 无表结构变更，旧库和整组备份可直接沿用。',
            '',
            '【数据】' + ('含脱敏演示数据，可直接登录体验。' if demo else '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
        ])

    if version == '17.9.18.2':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 转测单“提交研发会签”第一次点击即给结果：人数/账号/权限不满足时不落库，直接提示；满足后一次提交成功，不再出现“第一次没反应、第二次报会签进行中”。',
            '2. 修复审批实际成功却提示“审批失败：name _STATUS_CN is not defined”；审批完成自动回到转测单，并在转测单页内嵌“待我确认”卡片，审批人可直接看到版本、编号、周期、被测文件和需求/用例范围后同意或驳回。',
            '3. 测试负责人“我的工作台”补齐待接测通知：按转测单确认状态显示“测试接测”，点开即到对应任务。',
            '4. 修复执行页“保存本轮全部结果”报 v is not defined；批量保存后执行率与未执行数量同步刷新。',
            '5. 测试范围页补齐需求工单已定的测试范围、测试要点、实现方案、开发自测点、变更范围、验收标准，并逐条展示用例编号/标题/步骤/预期/优先级/类型/环境/设计方法；旧任务自动按需求回读补空，不覆盖转测快照。',
            '6. “有条件通过”始终提供遗留风险说明输入并强制至少 10 字；报告页列出未执行用例的具体编号和标题，不再只提示“还有 N 条”。',
            '7. “确认发布”增加二次提交锁、异常兜底与日志：发布后处理失败不再直接 500，而是明确提示版本是否已发布、仍停在待发布评审。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
        ])

    if version == '17.9.18.1':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 修复 Windows 数据备份页导入整组 zip 时报 WinError 32：程序先关闭压缩包句柄，再删除/移动临时文件，不再被自身占用。',
            '2. 需求工单方案页第 3 段“测试方案交接”在方案固定前只读，草稿保存不再预选/写入测试方案确认人。',
            '3. 点“固定方案”时在弹窗中一次性指定测试方案确认人、参与人和输出时间；固定后确认人只读，不能从方案页换人。',
            '4. 重复固定方案不提供确认人下拉，也不允许更换当前确认人；换人只在待测试方案阶段走“测试方案负责人转派”并写原因。',
            '5. 管理员修改已固定方案或已锁定测试方案前，必须在页面填写原因并显式开启修改窗口，写时间线与操作日志。',
            '6. 后端同步收紧方案页、测试方案页、用例新增/修改的编辑权限，避免页面隐藏但接口仍可写。',
            '7. 不改既有业务表结构；整组备份仍按“主库 + 插件库 + 插件包”恢复。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
        ])

    if version == '17.9.18.0':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 版本页部门测试概览把“发布前测试”和“发布后回归”分开两行显示：各自批次完成数、用例执行数、通过/失败/阻塞，不再合成一个通过率。',
            '2. 有条件发布的版本在页面顶部提示“未验收 N 条 · 不阻断发布，验收后自动关闭”，可直接跳到对应需求行；验收后自动消失。',
            '3. 任务累计从测试任务页的主视觉移到“转测单”页签，只保留一行小字；其他页签不再重复占位。',
            '4. 发布后回归的用例执行页标题旁增加“发布后回归 · 不改发布状态”只读标识，避免误以为回归会回退发布状态。',
            '5. 版本详情的需求分组、测试汇总、WBS 汇总增加 45 秒短缓存；任何写操作主动清空，写后立即看到新状态。',
            '6. 测试方法文档第 15/17 步同步为“已验收需求随发布自动关闭、未验收需求验收后再关闭”；发布页、发布说明、遗留清单、验收关闭快照统一口径。',
            '7. 条件通过批次的失败/阻塞改为“遗留风险”文案；只有存在未完成批次时才用红色异常提示，避免把条件通过当异常。',
            '8. 不改既有业务表结构；历史终稿包不回填 07/08，仅新生成的资料包按新口径生效。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version == '17.9.17.0':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 发布后回归轮沿用原发布轮已完成的转测会签与发布结论，不再重复研发确认；回归执行不会回退已发布状态。',
            '2. 后端补齐接测门禁：未接测的轮次不能通过页面或旧接口写入执行结果。',
            '3. 版本页部门测试改为真实的用例口径：按轮次统计通过/失败/阻塞，不再把需求条目数当用例数。',
            '4. 已发布版本不再把所有需求都折叠成“已完成”，待验收需求仍留在“当前进行”。',
            '5. 测试任务页顶部指标改为当前迭代口径，任务累计单独一行，避免主轮与回归轮两套进度互相矛盾。',
            '6. 部门测试首页显示当前迭代版本和对应软件版本编号，不再显示主轮编号。',
            '7. 版本履历测试报告识别、需求履历第 8 阶段文案、已关闭需求响应状态、发布节点重复“已发布”等文案问题已修正。',
            '8. 不改既有业务表结构；老数据缺失项继续按“—”弱化显示。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version == '17.9.16.9':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 新增版本履历和需求履历：从创建、纳需求、WBS、转测、会签、测试、评审到归档，8 个节点一屏看完。',
            '2. 版本发布后自动冻结履历快照；后续改数据不回写。老版本首次查看按现有数据生成“事后补档”。',
            '3. 缺失项普通用户统一显示“—”，不出现“缺失/待补”提示；平台管理员打开“管理员视图”才能看到缺失清单。',
            '4. 测试节点直接跳转部门测试：测试任务、用例执行、测试批次、原始报告均可打开；修复批次跳转 404。',
            '5. 发布终稿新增 07_履历、08_方案与测试方案；版本履历、需求履历、每条需求的实现方案和测试方案随包归档。',
            '6. 版本列表、版本详情、需求详情均增加履历入口；支持导出独立 HTML 和打印/PDF，导出链接自动带当前内网地址。',
            '7. 新增 fc_traces 表保存冻结快照；不改既有业务表，不影响原流程。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version == '17.9.16.8':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 发布评审改为两步进度：测试提交后锁定第一步，产品负责人再确认。',
            '2. 需求详情“报缺陷”只对测试、研发直接显示，其他角色折叠到“更多操作”。',
            '3. 版本页测试信息只留汇总与异常入口，用例和批次明细统一到部门测试查看。',
            '4. 需求池可按关闭来源筛选，一键找出“版本发布自动关闭”的需求。',
            '5. 不改业务表结构，不改既有数据和流程口径。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version == '17.9.16.7':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 取消需求提出人二次确认关闭，需求详情不再出现“确认关闭需求工单”。',
            '2. 关联版本发布评审通过后，已验收需求自动转为“已关闭”，写入关闭依据和时间线。',
            '3. 有条件发布只自动关闭已验收需求；未验收需求保留，验收后再自动关闭。',
            '4. 版本页显示本版已满足/未满足需求数量，未验收需求不再算作已满足。',
            '5. 启动时自动修正历史已发布版本中仍停在“验收通过/已发布”的需求。',
            '6. 不改业务表结构；只改关闭语义和版本发布联动。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version == '17.9.16.6':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 数据备份导入支持重新压缩的整组包，不再只认 zip 根目录下的 manifest.json。',
            '2. 支持有/无 manifest 的备份目录、单库备份、pluginpack 和 files 附件包。',
            '3. 坏包、空包、数据库损坏分别提示具体原因，不再统一报“不是有效的 zip”。',
            '4. 普通审批人、发起人不再显示审批实例底部的原始业务上下文 JSON，仅管理员可见。',
            '5. 不改业务表结构，不改审批流程。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version == '17.9.16.5':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 修复便携包未带流程引擎依赖，点“提交研发会签”报 SpiffWorkflow 未安装的问题。',
            '2. 流程引擎 SpiffWorkflow 与解析依赖 lxml 已直接内置到包里的 Python，换电脑无需联网安装。',
            '3. 研发会签、审批流、待办推进等所有内置审批功能恢复可用。',
            '4. 不改业务表结构、不改审批流程、不改既有业务数据。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version == '17.9.16.4':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 新建版本勾选需求后，提交即冻结需求范围，需求冻结日自动记为提交当天，不再要求手填。',
            '2. 未关闭缺陷改为按“产品 + 版本号”汇总；同版本号在不同产品下不再互相串数据。',
            '3. 没有测试任务归属的孤立缺陷不进入版本构成，避免误挂到某个版本。',
            '4. 本版只改冻结日期记录方式和缺陷关联口径，不改表结构。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version == '17.9.16.3':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 新建版本只允许产品负责人操作；普通用户会看到联系产品负责人的提示。',
            '2. 版本构成在方案没写测试范围时，会用已关联用例自动补全，不再误报缺失。',
            '3. 测试方案确认人、方案转派人、评审人、批量评审人等短名单也支持输入搜索。',
            '4. 新建版本勾选需求后，提交即冻结需求范围；按钮改为“提交并冻结需求”，不再单独点冻结。',
            '5. 只改权限、关联口径、下拉录入和建版冻结方式，不改表结构。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version == '17.9.16.2':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 全站提示停留时间加长，鼠标移入或键盘聚焦会暂停，移开继续，避免没看清就消失。',
            '2. 全局缺陷台账改为点“详情”按需加载，状态下拉和指派表单移入详情，列表更轻。',
            '3. 转测缺陷选择新增“显示全部”，不再受默认 30 条限制，可一次看到全部未关闭缺陷。',
            '4. 修复刚停服务后立即重启被误判“端口占用”的问题。',
            '5. 不改表结构、不改业务流程。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version == '17.9.16.0':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 发布资料包新增 WBS 交付任务清单：05_闭环清单/WBS交付任务.csv，列出任务、负责人、计划/实际时间和关闭判定。',
            '2. 资料中心 WBS 汇总增加任务状态，版本测试报告与资料包口径一致。',
            '3. 保留 v17.9.15.9 的转测入口收敛、任务页减重、缺陷分页和验收审计双字段。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version == '17.9.15.9':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 转测入口收敛到版本详情：部门测试不再提供“新建测试任务”；已有任务时按钮变为“继续当前转测”，不会重复建任务。',
            '2. 版本页“补充信息”合并为一个折叠区：日期校正、发布风险、纯回归一次性处理；已冻结需求/用例继续自动汇总，不重复填写。',
            '3. 测试任务页顶部新增全链路进度条：需求范围 → WBS → 转测会签 → 测试执行 → 发布评审，一眼看到当前在哪。',
            '4. 任务页按页签只取必要数据；缺陷台账每页 50 条，转测/回归缺陷下拉只列未关闭和最近 30 条，百条缺陷不再把页面撑满。',
            '5. 缺陷验收审计改为“登录名 + 显示名”双字段：新关闭记录可稳定定位到账号，历史记录保留原值。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version == '17.9.15.8':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 需求登记时立即生成工单号（产品-REQ-NNN），评审前列表、沟通、追溯都有编号；并发登记不会撞号。',
            '2. 修复“建了转测单版本就变测试中”：只有测试侧接测、开始执行或完成后，版本才进入测试中；待研发确认/待测试接收阶段保持开发中。',
            '3. 版本页转测阶段文案同步改为“开发收尾 · 转测待研发确认/待测试接测”，不再出现“测试中 · 待研发确认”与主状态矛盾。',
            '4. 保留 v17.9.15.7 的转测研发会签和版本构成自动汇总；版本构成仍只需冻结时确认一次，不重复填写已冻结内容。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version == '17.9.15.7':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 部门测试「转测单」接入系统内置审批引擎：产品负责人选择至少 2 名研发确认人发起会签，每位确认人收到待办，全部同意后自动进入「待测试接收」并写入范围快照。',
            '2. 任一确认人驳回后，其余会签任务自动取消；转测单退回修改，页面提示「上次会签被驳回」，修改后可重新发起，不再维护协议栈/物联网/平台侧三张固定确认卡。',
            '3. 版本规划「版本计划输入（元数据）」大表单下线，改为「版本构成」只读卡，自动汇总新建版本、需求方案、测试用例和缺陷台账，不再重复填写模块、客户、修改/测试范围。',
            '4. 冻结版本时必须勾选确认「本版本就是 N 条需求 / N 个模块 / N 条用例」，确认后写入构成指纹与确认人；转测单引用该指纹作为冻结依据。',
            '5. 需求、方案、模块、客户或计划日期变化会提示「版本构成已变化」；缺陷状态和用例数量不进入指纹，避免执行细节导致误报。',
            '6. 版本页只保留折叠的「发布风险补充」和「计划日期校正」，日常正文不再出现大段手工元数据。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version == '17.9.8.3':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. WBS 版本交付计划新增「结束月份」筛选，按任务结束日期归月，可与状态筛选叠加，月份写进 URL。',
            '2. 从需求业务阶段、规划视角、我的需求、需求总览、WBS、需求池、部门测试缺陷列表进入详情后，返回保留原筛选、分页和页签。',
            '3. 返回列表自动滚动到刚查看的工单/需求卡，黄色闪烁两次后自动取消，URL 高亮参数自动清理。',
            '4. 补齐我的需求待办、需求总览 V2 等入口的返回上下文；无 return_to 时按来源页兜底恢复。',
            '5. 不新增字段、不改表结构、不改现有流程。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version == '17.9.8.2':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 需求工单各页「报缺陷」统一改为淡红底按钮，和「登记需求」一眼区分。',
            '2. 从需求工单跳转到缺陷登记后，顶部增加「← 返回提需求」，可直接回到需求首页。',
            '3. 从部门测试缺陷管理直接进入登记页时不显示该按钮，避免多余入口。',
            '4. 不新增字段、不改表结构、不改现有流程。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version == '17.9.7.0':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 移除部门测试经典版插件，不再出现经典版入口、独立库和附件目录。',
            '2. 需求登记、新建版本、新建 WBS 项目、新建测试任务、登记缺陷、WBS 新建任务支持“保存草稿 / 提交”。',
            '3. 草稿只保存在本机浏览器，不创建半成品记录；提交成功后自动清理，附件需重新选择。',
            '4. 新建版本切换产品不再清空已填版本号、基线版本和日期；已勾选需求按新产品重新加载。',
            '5. 需求详情待评审时，优先级只在评审区修改，不再出现两个可编辑下拉。',
            '6. WBS 项目负责人不再重复出现在参与人；任务协作人改为可搜索多人选择。',
            '7. 缺陷关联任务选项补充日期和任务 ID，重名任务可区分；缺陷处理人提供人员建议。',
            '8. 不新增字段、不改表结构、不改现有流程。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '【升级提醒】从 v17.8 及更早版本升级，首次启动会自动迁移用例库，请先备份 app/data/dept_testing.db。',
            '',
        ])
    if version == '17.9.6.2':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 新建测试任务：转测单不再重复填写测试负责人，统一沿用第 1 段「接测人」。',
            '2. 文件获取只留一个入口，转测单下载地址自动回显，不再填两个 URL。',
            '3. 需求范围只在第 3 段确认一次，默认全选，取消勾选即排除。',
            '4. 任务说明写背景/客户/交付物，重点关注只写测试风险点，自动带值不再重复。',
            '5. 区分规划版本/软件版本编号、计划发布/测试起止日期；转测包自动带出。',
            '6. 任务详情页仍保留完整转测单编辑，不影响已有任务。',
            '7. 不新增字段、不改表结构、不改现有流程。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '【升级提醒】从 v17.8 及更早版本升级，首次启动会自动迁移用例库，请先备份 app/data/dept_testing.db。',
            '',
        ])
    if version == '17.9.6.1':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 全站人员/模块/需求/版本等候选下拉统一支持“输入关键词过滤”。',
            '2. 修复候选框里直接键入会拼上“请选择……”占位文字、导致搜不到人的问题。',
            '3. 修复审批流程新建页 JS 语法错误，审批节点与审批人搜索恢复正常。',
            '4. 修复 WBS 负责人/审批人在已有值后直接键入会拼字、搜不到人的问题。',
            '5. 产品切换后版本候选框同步清空，不再显示上一个产品的旧版本。',
            '6. 候选下拉支持 ↑↓ 键选择、Enter 确认、Esc 关闭；无结果和超过显示上限时给出提示。',
            '7. WBS「从版本导入需求」恢复“产品 → 该产品下的版本”两个选择框，不再混在一个下拉里。',
            '8. WBS「版本交付任务」筛选同步恢复为“产品 + 版本”两个选择框。',
            '9. 旧的“产品|版本”合并链接仍可打开，老入口和收藏链接不受影响。',
            '10. 本版不新增业务字段、不改表结构、不改现有流程。',
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '【升级提醒】从 v17.8 及更早版本升级，首次启动会自动迁移用例库，请先备份 app/data/dept_testing.db。',
            '',
        ])
    if version in ('17.9.5.1', '17.9.5.2', '17.9.5.3', '17.9.6.0'):
        extra = []
        if version in ('17.9.5.2', '17.9.5.3', '17.9.6.0'):
            extra = [
                '7. 缺陷列表和编辑页把测试任务里已有的需求归属显示为「已归属需求」，不再重复出现「转需求」。',
                '8. 需求页和缺陷页补了一句操作说明：报缺陷只进缺陷库；转需求才新建需求。',
            ]
        if version in ('17.9.5.3', '17.9.6.0'):
            extra += [
                '9. 任务缺陷带入了归属需求时，仍保留「转修复需求」，避免测试任务里的问题无法转成修复需求。',
                '10. 全局搜索的缺陷结果改为带关键词进入缺陷列表，不再跳回全量列表。',
                '11. 缺陷超过 300 条时明确提示当前只显示最近 300 条，可用关键词/状态/任务筛选找回更早记录。',
                '12. 本版为多角色全功能压测后的修复版，未改变缺陷表结构、状态机或现有流程。',
            ]
        if version == '17.9.6.0':
            extra += [
                '13. 需求列表改为分页查询，「待我处理」下推到 SQL，不再每次把全部未关闭需求读进内存逐行判断。',
                '14. 缺陷列表改为每页 50 条的服务端分页，显示总数和页码；大数据量下页面体积明显减小。',
                '15. 从需求/缺陷列表进入详情或编辑后，返回会带回原筛选、页码并高亮当前记录；需求列表新增 CSV 导出。',
                '16. 生产服务线程从 16 提升到 32、连接上限从 100 提升到 200；8,000 条需求、1,248 条缺陷实测 500 并发无错误。',
                '17. 本版不新增业务字段、不改缺陷表结构，原有流程和权限口径保持不变。',
            ]
        extra.append('')
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 需求工单列表、我的需求、需求总览、需求详情增加「报缺陷」入口，直接打开部门测试现有缺陷表单。',
            '2. 缺陷管理增加「转需求」入口，把缺陷转成需求时自动带出标题、描述、验收标准、来源和发现版本。',
            '3. 需求与缺陷用需求表已有 source_ref 互链，不新增字段、不改缺陷表结构、不做第二套缺陷表单。',
            '4. 同一条缺陷已转需求时，列表显示「已关联需求」，不再重复出现「转需求」；直接打开转需求页会提示已关联。',
            '5. 需求总览、业务阶段、规划视角入口保留；缺陷状态仍按原流程流转。',
            '6. 平台版本升至 v%s。' % version,
            *extra,
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '【升级提醒】从 v17.8 及更早版本升级，首次启动会自动迁移用例库，请先备份 app/data/dept_testing.db。',
            '',
        ])
    if version == '17.9.15.6':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 修复版本详情「展开到 WBS」时报 500：旧库/空库缺少 wbs_projects.product_code。',
            '2. 新增 schema 迁移 24，补齐 product_code、版本归属列，并按 version_product 回填旧项目。',
            '3. 每次启动做幂等结构自愈，恢复的旧库即使版本号已到 24 也能自动补列。',
            '4. 只加列、不回改业务数据；已有项目、任务、需求、版本保持原样。',
            '5. 已实测旧库升级、空库全新启动、20 并发展开和 280 次页面并发访问。',
            '',
            '【数据】首次启动自动创建空库，不携带任何演示账号或业务数据。',
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version == '17.9.15.5':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 负责人转派卡改为整行横向排布，和页面其他卡片同宽，去掉右侧大片空白。',
            '2. 当前负责人、接收人、转派原因、提交按钮一行对齐；窄屏自动折为两列。',
            '3. 测试方案负责人转派同步使用同一套整行卡片，两个页面风格一致。',
            '4. 不新增字段、不改表结构；后端转派校验保持原样。',
            '',
            '【数据】首次启动自动创建空库，不携带任何演示账号或业务数据。',
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version == '17.9.15.4':
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 需求工单「方案与验收」页顺序纠正：1 方案定义 → 2 验收与自测 → 3 测试方案交接。',
            '2. 方案编制任务改为一行四列，负责人转派卡收窄，去掉大片空白。',
            '3. 实现方案锁定后，方案页不再显示转派；测试方案确认人的转派移到「测试方案」页，未锁定/已锁定均有后端拦截。',
            '4. 从公共用例库选用例改为“引用”：只登记关系，不再向用例库复制重复用例；支持移除引用、软删后重选。',
            '5. 引用用例参与测试方案锁定和版本转测快照；重复转测不重复建用例。',
            '6. 用例选择改为搜索选择一体的组合框，并增加「用例类型」筛选。',
            '7. 不新增字段、不改表结构；沿用已有 qt_req_case_links。',
            '',
            '【数据】首次启动自动创建空库，不携带任何演示账号或业务数据。',
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
        ])
    if version in ('17.9.15.0','17.9.15.1'):
        return '\n'.join([
            '业务高效运转系统 v%s' % version,
            '=' * 56,
            '',
            '【启动】双击 启动系统.bat，浏览器访问 http://127.0.0.1:5000',
            '【停止】双击 停止系统.bat',
            '【默认账号】admin / admin123（首次登录后请改密）',
            '',
            '【本版变化 v%s】' % version,
            '',
            '1. 测试判「有条件通过」后，需求进入「待验收确认」，由产品负责人决定是否接受风险。',
            '2. 版本发布不再等于需求验收：发布只通知提出人，提出人确认后才关闭需求。',
            '3. 发布后版本可一键发起回归测试，复用原任务新开 REG 迭代，不再被「版本已发布」拦住。',
            '4. 实现方案负责人、测试方案确认人支持填写原因后转派，过程留痕。',
            '5. 缺陷自动带责任人，列表可直接改派。',
            '6. 完成迭代自动生成部门测试原始报告，评审稿/终稿资料包不再缺证据。',
            '7. 修复需求验收后版本发布类型不刷新、跨插件取错库、WBS 版本身份丢失等问题。',
            '8. 缺陷流转前必须有处理人，送验证/关闭前必须有解决方案；发布说明补过程追溯链接。',
            '9. 版本归档页新增「已发布版本」，可直接按版本看需求关闭、缺陷和资料包。',
            '10. 平台版本升至 v%s。' % version,
            '',
            '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                              '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
            '【备份】定期复制 app 下的 business.db 与 data 目录。',
            '',
            '【升级提醒】从 v17.9.0.x 升级无需迁移，按“整组恢复/只恢复数据”继承旧数据；升级前先备份业务库与 data 目录。',
            '',
        ])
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
        '1. 用例库收成一个实体：不再区分基础用例/需求定制用例/外部用例，取消基础回归套件和引用基础用例。',
        '2. 关联需求改为可选字段：需求工单测试方案新增的用例自动归集公共库；公共库只读展示、可跳转，不反向造需求用例。',
        '3. 模块成为唯一分类维度：设置页可新增、改名、改适用产品、排序、启停；仅测试管理员可维护。',
        '4. 用例库增加模板下载、导出、导入；导入按编号优先、无编号按标题+产品+模块匹配，输出新增/更新/跳过/错误。',
        '5. 需求工单可从公共库搜索并“复制为需求用例”；复制后独立编辑，不再维护引用/漂移。',
        '6. 任务测试范围可从公共库增补未挂需求的用例；有需求时自动写入任务范围。',
        '7. 长候选下拉统一支持输入过滤：模块、测试负责人、需求确认人、复制选择器等不再靠滚轮翻找。',
        '8. 首次启动自动迁移旧用例数据，迁移前有备份；旧表旧列保留一版，可回滚。',
        '9. 安装包内保留 V13 数据转换器，见 scripts\\V13数据转换说明.txt。',
        '10. 平台版本升至 v%s。' % version,
        '11. 修复左侧导航排序只对管理员生效：管理员拖拽保存后，普通员工同步使用同一顺序。',
        '12. 平台管理员可删除误登记的需求工单、错误建档的产品、错误创建的测试任务、误建的版本和客户档案。',
        '13. 版本删除前核验需求、WBS、测试任务/迭代、客户在用版本、资料包和其他版本基线/合回引用；有引用即拦截，无引用才删除。',
        '14. 客户删除前核验版本目标客户、需求工单和客户在用产品记录；产品删除补齐客户与资料中心引用检查。',
        '15. WBS 项目列表新增完成月份筛选：按项目结束日期归月，支持全部月份、本月、清除，月份下拉显示每月项目数。',
        '',
        '【数据】%s' % ('含脱敏演示数据，可直接登录体验。' if demo else
                          '首次启动自动创建空库，不携带任何演示账号或业务数据。'),
        '【备份】定期复制 app 下的 business.db 与 data 目录。',
        '',
        '【升级提醒】从 v17.8 及更早版本升级，首次启动会自动迁移用例库，请先备份 app/data/dept_testing.db；从 v17.9.0.x 升级无需迁移，按“整组恢复/只恢复数据”继承旧数据。',
        '',
    ]
    return '\n'.join(lines)


def install_vendor_python_deps(root):
    """把流程引擎依赖装进便携包自带的 Python，避免换电脑后缺包。

    SpiffWorkflow 是纯 Python；lxml 必须使用 cp311-win_amd64 轮子。
    这里只解包到 python/Lib/site-packages，不依赖构建机联网或本机环境。
    """
    site_dir = os.path.join(root, 'python', 'Lib', 'site-packages')
    if not os.path.isdir(site_dir):
        raise SystemExit('便携包自带 Python 不完整：缺少 %s' % site_dir)
    vendor_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'vendor')
    wheels = sorted(
        os.path.join(vendor_dir, n) for n in os.listdir(vendor_dir)
        if n.lower().endswith('.whl') and (n.lower().startswith('spiffworkflow-')
                                           or n.lower().startswith('lxml-'))
    ) if os.path.isdir(vendor_dir) else []
    need = {'spiffworkflow', 'lxml'}
    got = set()
    for wheel in wheels:
        got.add(os.path.basename(wheel).split('-')[0].lower())
        with zipfile.ZipFile(wheel) as z:
            z.extractall(site_dir)
    missing = need - got
    if missing:
        raise SystemExit('构建缺少流程引擎轮子：%s（请放入 tools/vendor）' % '、'.join(sorted(missing)))
    print('已内置流程引擎依赖：%s' % '、'.join(sorted(got)))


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
    install_vendor_python_deps(root)
    excluded = [x.strip() for x in args.exclude_plugins.split(',') if x.strip()]
    remove_plugins(app_dir, excluded)

    demo = bool(args.demo_src)
    if demo:
        copy_demo(args.demo_src, app_dir)
        zip_name = name + '-含演示数据.zip'
    else:
        zip_name = name + '-Windows便携版.zip'
        # 纯净包连业务附件一起清掉，避免把演示资料带进新环境。
        for rel in ('plugins/file_center/uploads', 'uploads'):
            p = os.path.join(app_dir, rel)
            if os.path.isdir(p):
                shutil.rmtree(p, ignore_errors=True)

    content = readme(args.version, demo, excluded)
    with open(os.path.join(root, '0-先看这个.txt'), 'w', encoding='utf-8-sig') as f:
        f.write(content)
    with open(os.path.join(root, '使用说明.txt'), 'w', encoding='utf-8-sig') as f:
        f.write(content)

    zip_path = os.path.join(os.path.abspath(args.out), zip_name)
    if os.path.exists(zip_path):
        os.remove(zip_path)
    make_zip(root, zip_path)
    print(zip_path)
    print(os.path.getsize(zip_path))


if __name__ == '__main__':
    main()
