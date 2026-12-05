# 经典版：只读用户候选，供用例评审人选择使用；不提供任何用户管理能力。
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from database import get_db
from models import User
from security import get_current_user

router = APIRouter(prefix="/api/users", tags=["user-lookup"])


@router.get("/selectable")
def selectable(db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    rows = (db.query(User)
            .filter(User.active.is_(True))
            .order_by(User.id)
            .all())
    return [{"id": u.id, "username": u.username,
             "display_name": u.display_name or u.username,
             "role": u.role} for u in rows]
