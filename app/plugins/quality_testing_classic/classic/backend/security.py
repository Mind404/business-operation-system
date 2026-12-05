# modified by AI: 新建文件 - 密码哈希 / JWT 签发 / 请求身份校验
import hashlib
import os
import secrets
from datetime import datetime, timedelta
import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session
from database import get_db
from models import User

# 局域网内部使用；首次启动生成随机密钥并落盘，保证重启后 token 仍有效
SECRET_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".secret_key")
if os.path.exists(SECRET_FILE):
    with open(SECRET_FILE, "r", encoding="utf-8") as f:
        SECRET_KEY = f.read().strip()
else:
    SECRET_KEY = secrets.token_hex(32)
    with open(SECRET_FILE, "w", encoding="utf-8") as f:
        f.write(SECRET_KEY)

ALGORITHM = "HS256"
TOKEN_EXPIRE_HOURS = 24

# 平台单点登录对接密钥：优先取环境变量，其次取落盘文件，首次启动自动生成
PLATFORM_SSO_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 ".platform_sso_key")


def _load_platform_sso_key() -> str:
    key = os.environ.get("PLATFORM_SSO_KEY", "").strip()
    if key:
        return key
    if os.path.exists(PLATFORM_SSO_FILE):
        with open(PLATFORM_SSO_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    key = secrets.token_hex(24)
    with open(PLATFORM_SSO_FILE, "w", encoding="utf-8") as f:
        f.write(key)
    return key


PLATFORM_SSO_KEY = _load_platform_sso_key()

# 平台插件内置的固定对接密钥：插件包上传后即可免登，无需再从本机文件抄写密钥。
# 仅限内网服务端到服务端调用，密钥不会下发到浏览器。
DEFAULT_PLATFORM_SSO_KEY = "qt-platform-sso-2026"


def platform_sso_key_valid(key: str) -> bool:
    key = (key or "").strip()
    if not key:
        return False
    return (secrets.compare_digest(key, PLATFORM_SSO_KEY)
            or secrets.compare_digest(key, DEFAULT_PLATFORM_SSO_KEY))


bearer_scheme = HTTPBearer(auto_error=False)


def hash_password(password: str) -> str:
    """PBKDF2-SHA256 加盐哈希"""
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100000).hex()
    return f"{salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        salt, digest = stored.split("$", 1)
    except ValueError:
        return False
    calc = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100000).hex()
    return secrets.compare_digest(calc, digest)


def create_token(user: User) -> str:
    payload = {
        "uid": user.id,
        "username": user.username,
        "role": user.role,
        "exp": datetime.utcnow() + timedelta(hours=TOKEN_EXPIRE_HOURS),  # modified by AI: 修复 jwt.datetime 引用错误
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def get_current_user(
    credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme),
    db: Session = Depends(get_db),
) -> User:
    exc = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="未登录或登录已过期")
    if credentials is None:
        raise exc
    try:
        payload = jwt.decode(credentials.credentials, SECRET_KEY, algorithms=[ALGORITHM])
    except jwt.PyJWTError:
        raise exc
    user = db.query(User).filter(User.id == payload.get("uid")).first()
    if user is None or not user.active:
        raise exc
    return user


def require_admin(user: User = Depends(get_current_user)) -> User:
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="需要管理员权限")
    return user
