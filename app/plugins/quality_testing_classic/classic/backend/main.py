# modified by AI: 新建文件 - FastAPI 应用入口
import os
import mimetypes
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from database import init_db, DB_PATH
from routers import (auth, rounds, analytics, campaigns, quality,
                     templates, feedback, whitepaper, user_lookup)

# modified by AI: 修复 Windows 注册表 MIME 映射异常导致 .js 被识别为 text/plain、ES Module 拒绝执行页面空白的问题
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("image/svg+xml", ".svg")
mimetypes.add_type("application/json", ".json")

app = FastAPI(title="版本测试系统", version="1.0.0")

# CORS：本地开发时 Vite 前端(5173)跨域访问后端(8000)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(user_lookup.router)
app.include_router(rounds.router)
app.include_router(campaigns.router)
app.include_router(quality.router)
app.include_router(quality.library_router)
app.include_router(analytics.router)
app.include_router(templates.router)
app.include_router(feedback.router)
app.include_router(whitepaper.router)


# 系统文档：白皮书 + 离线部署手册，挂在 /docs 下
DOCS_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "docs")
if os.path.isdir(DOCS_DIR):
    app.mount("/docs", StaticFiles(directory=DOCS_DIR, html=True), name="docs")


# modified by AI: 静态资源禁用缓存，避免浏览器继续执行已被删除的旧构建 bundle
class NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        return resp


@app.on_event("startup")
def startup():
    init_db()


@app.get("/api/health")
def health():
    """运行实例标识：平台启动器用它确认端口上是不是同一个库的经典版。"""
    return {"app": "quality_testing_classic",
            "db": os.path.abspath(DB_PATH), "pid": os.getpid()}


# 生产模式：托管前端构建产物 dist（先于 404 兜底注册）
DIST_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "frontend", "dist")
if os.path.isdir(DIST_DIR):
    app.mount("/assets", NoCacheStaticFiles(directory=os.path.join(DIST_DIR, "assets")),
              name="assets")

    @app.get("/{full_path:path}")
    def serve_spa(full_path: str):
        # 已裁掉的接口（用户/备份等）必须返回 404，不能被 SPA 兜底成 index.html
        if full_path.startswith("api/"):
            from fastapi import HTTPException
            raise HTTPException(status_code=404, detail="接口不存在")
        target = os.path.join(DIST_DIR, full_path)
        if full_path and os.path.isfile(target):
            return FileResponse(target)
        # 入口 HTML 禁用缓存，避免浏览器继续加载旧构建的 index.html 与已删除的旧资源
        return FileResponse(os.path.join(DIST_DIR, "index.html"),
                            headers={"Cache-Control": "no-cache, no-store, must-revalidate"})
