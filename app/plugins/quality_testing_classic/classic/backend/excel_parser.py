# 标准模板解析与模板生成：固定列顺序，不支持列映射
import io
from openpyxl import Workbook, load_workbook
from openpyxl.utils import get_column_letter

REQUIREMENT_COLUMNS = ["需求编号", "需求标题", "需求描述", "优先级", "需求类型", "所属模块", "验收标准", "需求类别", "体制类型"]
TESTPOINT_COLUMNS = ["测试点编号", "关联需求", "测试点标题", "设计方法", "预期结果"]
REQ_POINT_COLUMNS = ["需求编号", "需求标题", "需求描述", "验收标准", "优先级",
                     "需求类型", "需求类别", "体制类型", "所属模块", "研发人员", "测试人员",
                     "测试点编号", "测试点描述", "测试方法"]
# 合并模板表头 → 解析字段（按表头名定位，兼容列序调整前后的历史文件）
REQ_POINT_FIELD_MAP = {
    "需求编号": "req_code", "需求标题": "req_title", "需求描述": "req_description",
    "验收标准": "req_acceptance", "优先级": "req_priority",
    "需求类型": "req_type", "需求类别": "req_source", "需求来源": "req_source",
    "体制类型": "system_type",
    "所属模块": "req_module", "研发人员": "developer", "测试人员": "tester",
    "测试点编号": "point_code", "测试点描述": "point_title",
    "测试方法": "design_method",
}
# 表头无法识别时按调整前的旧固定列序兜底
REQ_POINT_LEGACY_INDEX = {"req_code": 0, "req_title": 1, "req_description": 2,
                          "req_module": 3, "req_priority": 4, "developer": 5,
                          "tester": 6, "point_code": 7, "point_title": 8,
                          "design_method": 9}

CASE_COLUMNS = ["用例编号", "用例标题", "关联需求", "关联测试点", "优先级", "用例类型",
                "测试环境", "前置条件", "步骤", "预期结果"]
# 用例模板表头 → 解析字段（按表头名定位，兼容历史列序）；关联列只填名称，不填编号
CASE_FIELD_MAP = {
    "用例编号": "code", "用例标题": "title",
    "关联需求": "requirement_title", "关联需求编号": "requirement_title",
    "关联测试点": "test_point_title", "关联测试点编号": "test_point_title",
    "优先级": "priority", "用例类型": "case_type", "测试环境": "test_env",
    "所属模块": "module", "前置条件": "precondition", "步骤": "steps",
    "预期结果": "expected",
}
# 表头无法识别时按旧固定列序兜底（旧模板含「所属模块」，且无「关联需求」列）
CASE_LEGACY_INDEX = {"code": 0, "title": 1, "test_point_title": 2, "priority": 3,
                     "case_type": 4, "module": 5, "precondition": 6,
                     "steps": 7, "expected": 8}

_TEMPLATE_META = {
    "requirements": {
        "columns": REQUIREMENT_COLUMNS,
        "sample": ["REQ-001", "示例需求标题", "需求描述说明", "高", "功能", "示例模块", "验收标准说明", "新增设计", "移动通信"],
    },
    "test-points": {
        "columns": TESTPOINT_COLUMNS,
        "sample": ["TP-001", "示例需求标题", "示例测试点标题", "等价类", "预期结果说明"],
    },
    "req-points": {
        "columns": REQ_POINT_COLUMNS,
        "sample": ["REQ-001", "示例需求标题", "需求描述说明", "验收标准说明", "高",
                   "功能", "新增设计", "移动通信", "示例模块", "张三", "李四", "TP-001", "示例测试点描述",
                   "等价类+边界值"],
    },
    "test-cases": {
        "columns": CASE_COLUMNS,
        "sample": ["TC-001", "示例用例标题", "示例需求标题", "示例测试点标题", "高", "手动",
                   "内场", "前置条件说明", "1. 步骤一；2. 步骤二", "预期结果说明"],
    },
}


def _cell_str(v) -> str:
    return "" if v is None else str(v).strip()


def _read_sheet(file_bytes: bytes):
    """读取首个工作表，返回 (表头行, 数据行)"""
    wb = load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
    ws = wb.worksheets[0]
    header, rows = None, []
    for row in ws.iter_rows(values_only=True):
        cells = [_cell_str(c) for c in row]
        if not any(cells):
            continue
        if header is None:
            header = cells
            continue
        rows.append(cells)
    wb.close()
    return header or [], rows


def _read_rows(file_bytes: bytes):
    """读取首个工作表，返回数据行（第一行视为表头并跳过）"""
    return _read_sheet(file_bytes)[1]


def _pick(row, index, width):
    return row[index] if index < len(row) and index < width else ""


def parse_requirements(file_bytes: bytes) -> list:
    rows = _read_rows(file_bytes)
    width = len(REQUIREMENT_COLUMNS)
    out = []
    for r in rows:
        item = {
            "code": _pick(r, 0, width),
            "title": _pick(r, 1, width),
            "description": _pick(r, 2, width),
            "priority": _pick(r, 3, width) or "中",
            "req_type": _pick(r, 4, width),
            "module": _pick(r, 5, width),
            "acceptance": _pick(r, 6, width),
            "source": _pick(r, 7, width),
            "system_type": _pick(r, 8, width),
        }
        if item["code"] or item["title"]:
            out.append(item)
    return out


def parse_test_points(file_bytes: bytes) -> list:
    rows = _read_rows(file_bytes)
    width = len(TESTPOINT_COLUMNS)
    out = []
    last_req_code = ""
    for r in rows:
        item = {
            "code": _pick(r, 0, width),
            "requirement_code": _pick(r, 1, width),
            "title": _pick(r, 2, width),
            "design_method": _pick(r, 3, width),
            "expected": _pick(r, 4, width),
        }
        # 关联需求编号列常按需求纵向合并：续行为空时沿用上一行的需求编号
        if not item["requirement_code"] and last_req_code:
            item["requirement_code"] = last_req_code
        elif item["requirement_code"]:
            last_req_code = item["requirement_code"]
        if item["code"] or item["title"]:
            out.append(item)
    return out


def parse_req_points(file_bytes: bytes) -> list:
    """合并模板：一行 = 一个测试点，需求列可重复（按需求编号去重）。
    列位置按表头名定位，兼容历史列序；需求列常按需求纵向合并：
    某行需求列全空但填了测试点信息时，沿用上一行的需求。"""
    header, rows = _read_sheet(file_bytes)
    idx = {}
    for i, name in enumerate(header):
        field = REQ_POINT_FIELD_MAP.get(name)
        if field and field not in idx:
            idx[field] = i
    if len(idx) < 3:  # 表头缺失或不规范，按旧固定列序解析
        idx = dict(REQ_POINT_LEGACY_INDEX)
    # 旧模板没有「验收标准」/「需求类型」列：返回 None 表示文件未提供该列，导入时不覆盖已有值
    has_acceptance = "req_acceptance" in idx
    has_req_type = "req_type" in idx
    has_req_source = "req_source" in idx
    has_system_type = "system_type" in idx

    def get(cells, field):
        i = idx.get(field)
        return _pick(cells, i, len(cells)) if i is not None else ""

    out = []
    last_req = None
    for r in rows:
        item = {
            "req_code": get(r, "req_code"),
            "req_title": get(r, "req_title"),
            "req_description": get(r, "req_description"),
            "req_acceptance": get(r, "req_acceptance") if has_acceptance else None,
            "req_module": get(r, "req_module"),
            "req_priority": get(r, "req_priority") or "中",
            "req_type": get(r, "req_type") if has_req_type else None,
            "req_source": get(r, "req_source") if has_req_source else None,
            "system_type": get(r, "system_type") if has_system_type else None,
            "developer": get(r, "developer"),
            "tester": get(r, "tester"),
            "point_code": get(r, "point_code"),
            "point_title": get(r, "point_title"),
            "design_method": get(r, "design_method"),
        }
        if not (item["req_code"] or item["req_title"]):
            if last_req and (item["point_code"] or item["point_title"]):
                for k, v in last_req.items():
                    item[k] = v
        else:
            last_req = {k: item[k] for k in (
                "req_code", "req_title", "req_description", "req_acceptance",
                "req_module", "req_priority", "req_type", "req_source",
                "system_type", "developer", "tester")}
        if (item["req_code"] or item["req_title"] or item["point_code"]
                or item["point_title"]):
            out.append(item)
    return out


def parse_test_cases(file_bytes: bytes) -> list:
    """列位置按表头名定位；关联需求/关联测试点只按名称匹配（历史模板编号列也可解析）。
    旧模板的「所属模块」仍可解析，新模板使用「测试环境」。"""
    header, rows = _read_sheet(file_bytes)
    idx = {}
    for i, name in enumerate(header):
        field = CASE_FIELD_MAP.get(name)
        if field and field not in idx:
            idx[field] = i
    if len(idx) < 3:  # 表头缺失或不规范，按旧固定列序解析
        idx = dict(CASE_LEGACY_INDEX)
    # 模板中不含该列时返回 None，导入时不覆盖库里已有值
    has_env = "test_env" in idx
    has_module = "module" in idx

    def get(cells, field):
        i = idx.get(field)
        return _pick(cells, i, len(cells)) if i is not None else ""

    out = []
    for r in rows:
        item = {
            "code": get(r, "code"),
            "title": get(r, "title"),
            "requirement_title": get(r, "requirement_title"),
            "test_point_title": get(r, "test_point_title"),
            "priority": get(r, "priority") or "中",
            "case_type": get(r, "case_type"),
            "test_env": get(r, "test_env") if has_env else None,
            "module": get(r, "module") if has_module else None,
            "precondition": get(r, "precondition"),
            "steps": get(r, "steps"),
            "expected": get(r, "expected"),
        }
        if item["code"] or item["title"]:
            out.append(item)
    return out


def build_template(kind: str) -> bytes:
    """生成标准导入模板（表头 + 一行示例）"""
    meta = _TEMPLATE_META[kind]
    wb = Workbook()
    ws = wb.active
    ws.title = "标准模板"
    ws.append(meta["columns"])
    ws.append(meta["sample"])
    for idx, _ in enumerate(meta["columns"], start=1):
        ws.column_dimensions[get_column_letter(idx)].width = 18
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_sheet(columns: list, rows: list, sheet_name: str = "数据") -> bytes:
    """导出数据为 xlsx：列序与导入模板一致，导出文件可直接回导"""
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name
    ws.append(columns)
    for r in rows:
        ws.append(r)
    for idx, _ in enumerate(columns, start=1):
        ws.column_dimensions[get_column_letter(idx)].width = 18
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
