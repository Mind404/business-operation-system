# 系统白皮书：专用接口稳定提供内容展示与下载，不依赖 /docs 静态目录挂载
# 背景：部署包若遗漏 docs/ 目录，静态挂载缺失导致 /docs/** 请求 404，
#      改为 API 按多候选路径查找文件，并保留下载入口作为兜底。
import os
from urllib.parse import quote

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

router = APIRouter(prefix="/api/whitepaper", tags=["whitepaper"])

# 白皮书相对路径（docs 目录可能位于项目根或 backend 目录内）
WP_REL = os.path.join("docs", "quality-testing-whitepaper",
                      "quality-testing-whitepaper.html")

MISSING_MSG = ("白皮书文件未随系统部署（缺少 docs/quality-testing-whitepaper/），"
               "请联系管理员补齐部署文件；也可先尝试「下载 HTML」入口")


def whitepaper_candidates() -> list:
    """按优先级返回白皮书候选路径：项目根 docs/ → backend/docs/"""
    backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    root_dir = os.path.dirname(backend_dir)
    return [os.path.join(root_dir, WP_REL), os.path.join(backend_dir, WP_REL)]


def find_whitepaper() -> str:
    for path in whitepaper_candidates():
        if os.path.isfile(path):
            return path
    return ""


def _response(download: bool) -> FileResponse:
    path = find_whitepaper()
    if not path:
        raise HTTPException(status_code=404, detail=MISSING_MSG)
    if download:
        fname = quote("版本测试系统白皮书.html")
        headers = {"Content-Disposition":
                   f"attachment; filename*=UTF-8''{fname}"}
    else:
        headers = {"Cache-Control": "no-cache, must-revalidate"}
    return FileResponse(path, media_type="text/html", headers=headers)


@router.get("")
def get_whitepaper():
    """白皮书内容（HTML），前端 iframe 直接加载"""
    return _response(download=False)


@router.get("/download")
def download_whitepaper():
    """白皮书下载（浏览器本地打开查看的兜底入口）"""
    return _response(download=True)
