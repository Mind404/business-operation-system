# 经典版：只保留平台单点登录与当前用户信息。
# 用户管理、登录、改密属于平台已承接的能力，本系统不再提供。
import secrets

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from database import get_db
from models import User
from security import (create_token, hash_password, get_current_user,
                      platform_sso_key_valid)

router = APIRouter(prefix="/api/auth", tags=["auth"])


class PlatformSsoIn(BaseModel):
    """平台（业务高效运转系统）服务端调用本系统签发登录态"""
    username: str
    display_name: str = ""
    role: str = "user"


PLATFORM_ROLE_MAP = {"platform_admin": "admin", "admin": "admin", "user": "user"}


@router.post("/platform-sso")
def platform_sso(data: PlatformSsoIn, x_platform_key: str = Header(""),
                 db: Session = Depends(get_db)):
    """平台账号免登：校验对接密钥后，按用户名映射/自动创建本系统账号并签发 token。
    仅允许服务端调用（密钥不可下发到浏览器）。"""
    if not platform_sso_key_valid(x_platform_key):
        raise HTTPException(status_code=403, detail="平台对接密钥无效")
    username = data.username.strip()
    if not username:
        raise HTTPException(status_code=400, detail="用户名不能为空")
    user = db.query(User).filter(User.username == username).first()
    mapped_role = PLATFORM_ROLE_MAP.get(data.role, "user")
    if user is None:
        user = User(username=username,
                    display_name=data.display_name.strip() or username,
                    password_hash=hash_password(secrets.token_hex(16)),
                    role=mapped_role, active=True)
        db.add(user)
        db.commit()
        db.refresh(user)
    else:
        # 平台是账号与权限的唯一来源：老库同名账号不能凭历史角色越权
        user.display_name = data.display_name.strip() or user.display_name or username
        user.role = mapped_role
        user.active = True
        db.commit()
        db.refresh(user)
    if not user.active:
        raise HTTPException(status_code=403, detail="账号已被禁用，请联系平台管理员")
    return {
        "token": create_token(user),
        "user": {"id": user.id, "username": user.username,
                 "display_name": user.display_name, "role": user.role},
    }


@router.get("/me")
def me(user: User = Depends(get_current_user)):
    return {"id": user.id, "username": user.username,
            "display_name": user.display_name, "role": user.role}
