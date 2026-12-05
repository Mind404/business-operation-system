# 标准模板下载
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response

from models import User
from security import get_current_user
import excel_parser as xp

router = APIRouter(prefix="/api/templates", tags=["templates"])

KIND_NAMES = {
    "requirements": "requirements_template.xlsx",
    "test-points": "test_points_template.xlsx",
    "req-points": "req_points_template.xlsx",
    "test-cases": "test_cases_template.xlsx",
}


@router.get("/{kind}")
def download_template(kind: str, user: User = Depends(get_current_user)):
    if kind not in KIND_NAMES:
        raise HTTPException(status_code=404, detail="未知模板类型")
    data = xp.build_template(kind)
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{KIND_NAMES[kind]}"'},
    )
