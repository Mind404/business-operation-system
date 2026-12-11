# -*- coding: utf-8 -*-
"""Excel 导入导出与测试报告解析（无第三方依赖，仅 openpyxl 与标准库）。

导入模板与外部系统保持一致（列名定位，兼容历史列序）：
  需求 / 测试点 / 需求+测试点合并 / 用例。
报告解析：junit xml、pytest json、robot xml、docx 表格、Excel 表格；
匹配打分沿用外部系统：编号精确 100 → 括号中文 90 → 标题 85 → 编号包含 80 →
括号包含 75 → 归一化包含 60 → 原文包含 55 → 分词命中 50。
"""
import io
import json
import re
import zipfile
import xml.etree.ElementTree as ET

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

REQUIREMENT_COLUMNS = ['需求编号', '需求标题', '需求描述', '优先级', '需求类型', '所属模块', '验收标准', '需求类别', '体制类型']
TESTPOINT_COLUMNS = ['测试点编号', '关联需求', '测试点标题', '设计方法', '预期结果']
REQ_POINT_COLUMNS = ['需求编号', '需求标题', '需求描述', '验收标准', '优先级', '需求类型', '需求类别',
                     '体制类型', '所属模块', '研发人员', '测试人员', '测试点编号', '测试点描述', '测试方法']
CASE_COLUMNS = ['用例编号', '用例标题', '关联需求', '关联测试点', '优先级', '用例类型', '测试环境', '前置条件', '步骤', '预期结果', '第三方用例编号']
LIBRARY_COLUMNS = ['用例编号', '用例标题', '产品', '所属模块', '关联需求', '优先级', '用例类型',
                   '测试环境', '测试方法', '前置条件', '操作步骤', '预期结果', '负责人', '状态']

REQ_POINT_FIELD_MAP = {
    '需求编号': 'req_code', '需求标题': 'req_title', '需求描述': 'req_description',
    '验收标准': 'req_acceptance', '优先级': 'req_priority', '需求类型': 'req_type',
    '需求类别': 'req_source', '需求来源': 'req_source', '体制类型': 'system_type',
    '所属模块': 'req_module', '研发人员': 'developer', '测试人员': 'tester',
    '测试点编号': 'point_code', '测试点描述': 'point_title', '测试点标题': 'point_title',
    '测试方法': 'design_method',
}
REQ_POINT_LEGACY_INDEX = {'req_code': 0, 'req_title': 1, 'req_description': 2, 'req_module': 3,
                          'req_priority': 4, 'developer': 5, 'tester': 6, 'point_code': 7,
                          'point_title': 8, 'design_method': 9}

CASE_FIELD_MAP = {
    '用例编号': 'code', '用例标题': 'title', '用例名称': 'title',
    '关联需求': 'demand_no', '关联需求编号': 'demand_no',
    '关联测试点': 'test_point_title', '关联测试点编号': 'test_point_title',
    '第三方用例编号': 'ref_code', '外部编号': 'ref_code', '用例标识': 'ref_code',
    '优先级': 'priority', '用例类型': 'case_type', '测试环境': 'test_env',
    '产品': 'product_code', '产品编码': 'product_code',
    '所属模块': 'module', '模块': 'module',
    '前置条件': 'precondition', '步骤': 'steps', '操作步骤': 'steps',
    '预期结果': 'expected', '负责人': 'maintainer', '状态': 'status',
    '测试方法': 'design_method',
}
CASE_LEGACY_INDEX = {'code': 0, 'title': 1, 'test_point_title': 2, 'priority': 3,
                     'case_type': 4, 'module': 5, 'precondition': 6, 'steps': 7, 'expected': 8}

_TEMPLATE_META = {
    'requirements': (REQUIREMENT_COLUMNS, ['REQ-001', '网关 OTA 升级失败自动回滚', '升级失败后 30 秒内回滚到上一版本',
                                           '高', '功能', 'OTA', '升级失败可回滚且日志可追溯', '新增设计', '移动通信']),
    'test-points': (TESTPOINT_COLUMNS, ['TP-001', 'REQ-001', '断网中途升级', '异常分析', '回滚成功且不影响业务']),
    'req-points': (REQ_POINT_COLUMNS, ['REQ-001', '网关 OTA 升级失败自动回滚', '升级失败后回滚', '回滚成功',
                                       '高', '功能', '新增设计', '移动通信', 'OTA', '张三', '李四',
                                       'TP-001', '断网中途升级', '异常分析+边界值']),
    'test-cases': (CASE_COLUMNS, ['TC-001', '断网中途升级可回滚', '网关 OTA 升级失败自动回滚', '断网中途升级',
                                  '高', '手动', '内场', '设备已升级到上一版本', '1. 开始升级；2. 断开网络；3. 等待 60 秒',
                                  '自动回滚且版本号恢复', 'TC_OTA_1_1']),
}


def _s(v):
    if v is None:
        return ''
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _read_sheet(data):
    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    ws = wb.worksheets[0]
    rows = []
    for row in ws.iter_rows(values_only=True):
        cells = [_s(c) for c in row]
        if any(cells):
            rows.append(cells)
    wb.close()
    return rows


def _header_map(header, mapping):
    idx = {}
    for i, name in enumerate(header):
        key = mapping.get((name or '').strip())
        if key and key not in idx:
            idx[key] = i
    return idx


def _get(row, idx, field):
    i = idx.get(field)
    if i is None or i >= len(row):
        return ''
    return row[i]


def parse_requirements(data):
    rows = _read_sheet(data)
    if not rows:
        return []
    header, body = rows[0], rows[1:]
    idx = _header_map(header, {
        '需求编号': 'code', '需求标题': 'title', '需求名称': 'title', '需求描述': 'description',
        '优先级': 'priority', '需求类型': 'req_type', '所属模块': 'module', '模块': 'module',
        '验收标准': 'acceptance', '需求类别': 'source', '需求来源': 'source', '体制类型': 'system_type',
        '研发人员': 'developer', '测试人员': 'tester'})
    if len(idx) < 2:  # 无表头或表头不规范 → 固定列序兜底
        idx = {'code': 0, 'title': 1, 'description': 2, 'priority': 3, 'req_type': 4,
               'module': 5, 'acceptance': 6, 'source': 7, 'system_type': 8}
        body = rows
    out = []
    for r in body:
        item = {k: _get(r, idx, k) for k in ('code', 'title', 'description', 'priority', 'req_type',
                                             'module', 'acceptance', 'source', 'system_type',
                                             'developer', 'tester')}
        item['priority'] = item['priority'] or '中'
        if item['code'] or item['title']:
            out.append(item)
    return out


def parse_test_points(data):
    rows = _read_sheet(data)
    if not rows:
        return []
    header, body = rows[0], rows[1:]
    idx = _header_map(header, {'测试点编号': 'code', '关联需求': 'requirement_code', '关联需求编号': 'requirement_code',
                               '测试点标题': 'title', '测试点描述': 'title', '设计方法': 'design_method',
                               '预期结果': 'expected'})
    if len(idx) < 2:
        idx = {'code': 0, 'requirement_code': 1, 'title': 2, 'design_method': 3, 'expected': 4}
        body = rows
    out, last_req = [], ''
    for r in body:
        item = {k: _get(r, idx, k) for k in ('code', 'requirement_code', 'title', 'design_method', 'expected')}
        if not item['requirement_code'] and last_req:
            item['requirement_code'] = last_req
        elif item['requirement_code']:
            last_req = item['requirement_code']
        if item['code'] or item['title']:
            out.append(item)
    return out


def parse_req_points(data):
    """合并模板：一行一个测试点，需求按编号纵向合并延续。"""
    rows = _read_sheet(data)
    if not rows:
        return []
    header, body = rows[0], rows[1:]
    idx = _header_map(header, REQ_POINT_FIELD_MAP)
    if len(idx) < 3:
        idx = dict(REQ_POINT_LEGACY_INDEX)
        body = rows
    has = {k: (k in idx) for k in ('req_acceptance', 'req_type', 'req_source', 'system_type')}
    out, last = [], None
    for r in body:
        item = {}
        for k in REQ_POINT_FIELD_MAP.values():
            item[k] = _get(r, idx, k) if (idx.get(k) is not None) else ''
        if not has['req_acceptance']:
            item['req_acceptance'] = None
        if not has['req_type']:
            item['req_type'] = None
        if not has['req_source']:
            item['req_source'] = None
        if not has['system_type']:
            item['system_type'] = None
        item['req_priority'] = item.get('req_priority') or '中'
        if not (item['req_code'] or item['req_title']):
            if last and (item['point_code'] or item['point_title']):
                for k, v in last.items():
                    item[k] = v
        else:
            last = {k: item[k] for k in ('req_code', 'req_title', 'req_description', 'req_acceptance',
                                         'req_module', 'req_priority', 'req_type', 'req_source',
                                         'system_type', 'developer', 'tester')}
        if item['req_code'] or item['req_title'] or item['point_code'] or item['point_title']:
            out.append(item)
    return out


def parse_test_cases(data):
    rows = _read_sheet(data)
    if not rows:
        return []
    header, body = rows[0], rows[1:]
    idx = _header_map(header, CASE_FIELD_MAP)
    if len(idx) < 3:
        idx = dict(CASE_LEGACY_INDEX)
        body = rows
    out = []
    for r in body:
        item = {k: _get(r, idx, k) for k in ('code', 'title', 'demand_no', 'test_point_title',
                                             'priority', 'case_type', 'test_env', 'product_code', 'module',
                                             'precondition', 'steps', 'expected', 'maintainer', 'status',
                                             'design_method', 'ref_code')}
        item['priority'] = item['priority'] or '中'
        if item['code'] or item['title']:
            out.append(item)
    return out


def build_template(kind):
    cols, sample = _TEMPLATE_META[kind]
    wb = Workbook()
    ws = wb.active
    ws.title = '标准模板'
    ws.append(cols)
    head_fill = PatternFill('solid', fgColor='EAF1FF')
    for i, _ in enumerate(cols, 1):
        c = ws.cell(row=1, column=i)
        c.font = Font(bold=True, color='1F3A6E')
        c.fill = head_fill
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        ws.column_dimensions[get_column_letter(i)].width = 20
    ws.freeze_panes = 'A2'
    guide = wb.create_sheet('填写说明')
    guide.append(['列名', '示例（仅参考，不要写进数据表）'])
    for col, val in zip(cols, sample):
        guide.append([col, val])
    for i in (1, 2):
        guide.column_dimensions[get_column_letter(i)].width = 28 if i == 2 else 18
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_sheet(columns, rows, sheet_name='数据'):
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name
    ws.append(columns)

    def safe(v):
        if isinstance(v, str) and v[:1] in ('=', '+', '-', '@'):
            return "'" + v
        return v

    for r in rows:
        ws.append([safe(v) for v in r])
    head_fill = PatternFill('solid', fgColor='EAF1FF')
    for i, _ in enumerate(columns, 1):
        c = ws.cell(row=1, column=i)
        c.font = Font(bold=True, color='1F3A6E')
        c.fill = head_fill
        c.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        ws.column_dimensions[get_column_letter(i)].width = 18
    ws.freeze_panes = 'A2'
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ---------------- 结果判定 ----------------
PASS_WORDS = ('pass', 'passed', '通过', '成功', 'ok', 'yes', 'y', '正常')
FAIL_WORDS = ('fail', 'failed', '失败', '不通过', 'error', 'err', 'ng', 'no', '异常')
BLOCK_WORDS = ('block', 'blocked', '阻塞', '跳过', 'skip', 'skipped', '未执行', 'not run', 'notrun', 'na', 'n/a')


def classify_result(raw):
    s = (raw or '').strip().lower()
    if not s:
        return 'notrun'
    if s in PASS_WORDS or any(w == s for w in PASS_WORDS):
        return 'pass'
    if any(w in s for w in FAIL_WORDS):
        return 'fail'
    if any(w in s for w in BLOCK_WORDS):
        return 'blocked'
    if any(w in s for w in PASS_WORDS):
        return 'pass'
    return 'notrun'


# ---------------- 报告解析 ----------------
def _norm(s):
    if not s:
        return ''
    s = re.sub(r'[\s\u00a0]+', '', s)
    s = re.sub(r'[()\[\]【】（）]', '', s)
    s = s.lower()
    s = re.sub(r'^test[_\-.]+', '', s)
    return s.replace('::', '.')


def guess_format(filename, head=b''):
    name = (filename or '').lower()
    if name.endswith(('.xml', '.junit', '.junitxml')):
        if b'robot' in head[:800].lower():
            return 'robot'
        return 'junit'
    if name.endswith('.json'):
        return 'pytest-json'
    if name.endswith('.docx'):
        return 'docx'
    if name.endswith(('.xlsx', '.xlsm')):
        return 'excel'
    return 'unknown'


def parse_junit(data):
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return []
    out = []
    suites = [root] if root.tag == 'testsuite' else root.findall('.//testsuite')
    for suite in suites:
        for tc in suite.findall('testcase'):
            name = tc.attrib.get('name', '')
            cls = tc.attrib.get('classname', '')
            result, notes = 'pass', []
            for child in tc:
                if child.tag in ('failure', 'error'):
                    result = 'fail'
                    notes.append((child.attrib.get('message') or child.text or '')[:300])
                elif child.tag == 'skipped':
                    result = 'blocked'
            out.append({'title': ('%s::%s' % (cls, name)) if cls else name, 'result': result,
                        'raw_result': 'pass' if result == 'pass' else result, 'note': '\n'.join(notes)})
    return out


def parse_robot(data):
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return []
    out = []
    for test in root.iter('test'):
        name = test.attrib.get('name', '')
        status = test.find('status')
        raw = status.attrib.get('status', '') if status is not None else ''
        out.append({'title': name, 'result': classify_result(raw), 'raw_result': raw, 'note': ''})
    return out


def parse_pytest_json(data):
    try:
        obj = json.loads(data)
    except Exception:
        return []
    out = []
    tests = obj.get('tests') if isinstance(obj, dict) else None
    tests = tests or (obj.get('testcases') if isinstance(obj, dict) else None) or []
    for t in tests:
        nodeid = t.get('nodeid') or t.get('name') or ''
        outcome = (t.get('outcome') or t.get('result') or '').lower()
        title = nodeid.split('::', 1)[1] if '::' in nodeid else nodeid
        title = title.split('[')[0].strip()
        out.append({'title': title, 'result': classify_result(outcome),
                    'raw_result': outcome or 'passed', 'note': str(t.get('longrepr') or t.get('message') or '')[:300]})
    return out


def _docx_tables(data):
    """标准库解析 docx 表格：返回 [[[cell, ...], ...], ...]"""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            xml = z.read('word/document.xml')
    except Exception:
        return []
    ns = {'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return []
    tables = []
    for tbl in root.iter('{%s}tbl' % ns['w']):
        rows = []
        for tr in tbl.findall('w:tr', ns):
            cells = []
            for tc in tr.findall('w:tc', ns):
                texts = [node.text or '' for node in tc.iter('{%s}t' % ns['w'])]
                cells.append(''.join(texts).strip())
            rows.append(cells)
        if rows:
            tables.append(rows)
    return tables


def parse_docx(data):
    out = []
    for rows in _docx_tables(data):
        if not rows:
            continue
        header = rows[0]
        name_idx = result_idx = -1
        for i, h in enumerate(header):
            hl = (h or '').lower()
            if name_idx < 0 and any(k in hl for k in ('用例', '测试项', '测试点', 'case', 'title', '项目')):
                name_idx = i
            if result_idx < 0 and any(k in hl for k in ('结果', '状态', '结论', 'result', 'status')):
                result_idx = i
        if name_idx < 0 or result_idx < 0:
            continue
        for r in rows[1:]:
            if name_idx >= len(r):
                continue
            title = (r[name_idx] or '').strip()
            raw = (r[result_idx] if result_idx < len(r) else '').strip()
            if not title:
                continue
            out.append({'title': title, 'result': classify_result(raw), 'raw_result': raw, 'note': ''})
    return out


def parse_excel(data):
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        return []
    out = []
    for ws in wb.worksheets:
        rows = [[_s(c) for c in r] for r in ws.iter_rows(values_only=True)]
        rows = [r for r in rows if any(r)]
        if not rows:
            continue
        header = rows[0]
        name_idx, name_best = -1, 0
        result_idxs = []
        for i, h in enumerate(header):
            hl = (h or '').strip().lower().replace(' ', '')
            if any(k in hl for k in ('需求', 'requirement')):
                continue
            score = 0
            if any(k in hl for k in ('用例', '测试项', 'case')):
                score += 3
            if any(k in hl for k in ('标题', '名称', '描述', 'title', 'name')):
                score += 2
            if any(k in hl for k in ('编号', 'id', 'code')):
                score -= 2
            if score > name_best:
                name_idx, name_best = i, score
            if any(k in hl for k in ('结果', '状态', 'result', 'status')):
                exact = 3 if hl in ('结果', '状态', 'result', 'status') else 1
                result_idxs.append((exact, i))
        result_idxs = [i for _, i in sorted(result_idxs, key=lambda x: -x[0])]
        if name_idx < 0 or not result_idxs:
            continue
        for r in rows[1:]:
            if name_idx >= len(r):
                continue
            title = (r[name_idx] or '').strip()
            if not title:
                continue
            raw = ''
            for i in result_idxs:
                if i < len(r) and r[i].strip():
                    raw = r[i].strip()
                    break
            out.append({'title': title, 'result': classify_result(raw), 'raw_result': raw, 'note': ''})
    wb.close()
    return out


FORMAT_LABEL = {'junit': 'pytest-junitxml', 'robot': 'robot', 'pytest-json': 'pytest-json',
                'docx': 'word-docx', 'excel': 'excel'}


def parse_report(filename, data):
    fmt = guess_format(filename, data[:1000] if data else b'')
    if fmt == 'junit':
        rows = parse_junit(data)
    elif fmt == 'robot':
        rows = parse_robot(data)
    elif fmt == 'pytest-json':
        rows = parse_pytest_json(data)
    elif fmt == 'docx':
        rows = parse_docx(data)
    elif fmt == 'excel':
        rows = parse_excel(data)
    else:
        rows = []
        if data.strip().startswith(b'<'):
            rows = parse_junit(data) or parse_robot(data)
        else:
            rows = parse_pytest_json(data)
    return FORMAT_LABEL.get(fmt, 'unknown'), rows


def _codes(title):
    return [x for x in re.findall(r'[A-Za-z]{2,}[_-]\w+', title or '')]


def _paren(title):
    for pat in (r'[（(]([^）)]+)[）)]', r'\[([^\]]+)\]', r'【([^】]+)】'):
        m = re.search(pat, title or '')
        if m:
            return m.group(1).strip()
    return ''


def match_cases(parsed, cases):
    """cases: [{id, code, ref_code, title}] → 每行补 match_id/score/mode。"""
    out = []
    pool = list(cases)
    for p in parsed:
        p_title = p.get('title') or ''
        p_norm = _norm(p_title)
        p_codes = [_norm(x) for x in _codes(p_title)]
        p_paren = _norm(_paren(p_title))
        best, best_score, best_mode = None, 0, ''
        for c in pool:
            tn, nn, rcn = _norm(c.get('title')), _norm(c.get('code')), _norm(c.get('ref_code'))
            score, mode = 0, ''
            if p_codes and any(pc and (pc == rcn or pc == nn) for pc in p_codes):
                score, mode = 100, '编号精确匹配'
            elif p_paren and tn and p_paren == tn:
                score, mode = 90, '括号中文精确匹配'
            elif p_norm and tn and p_norm == tn:
                score, mode = 85, '标题精确匹配'
            elif p_codes and rcn and any(pc in rcn or rcn in pc for pc in p_codes):
                score, mode = 80, '编号包含匹配'
            elif p_paren and tn and (p_paren in tn or tn in p_paren):
                score, mode = 75, '括号中文包含'
            elif p_norm and tn and (p_norm in tn or tn in p_norm):
                score, mode = 60, '归一化包含'
            elif p_title and tn and (p_title in tn or tn in p_title):
                score, mode = 55, '原文包含'
            elif p_norm and tn:
                a = set(re.split(r'[_\-.\s()（）]', p_norm)) - {''}
                b = set(re.split(r'[_\-.\s()（）]', tn)) - {''}
                if a & b:
                    score = int(50 * len(a & b) / max(len(a | b), 1))
                    mode = '分词命中 %d/%d' % (len(a & b), len(a | b))
            if score > best_score:
                best, best_score, best_mode = c, score, mode
        row = dict(p)
        row.update({'match_id': best['id'] if best else None,
                    'match_code': best.get('code') if best else '',
                    'match_title': best.get('title') if best else '',
                    'match_score': best_score, 'match_mode': best_mode})
        out.append(row)
    return out
