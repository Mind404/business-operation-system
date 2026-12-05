# 系统使用问题及优化反馈：所有用户可提交，管理员统一处理
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from database import get_db
from models import Feedback, User
from security import get_current_user, require_admin

router = APIRouter(prefix="/api/feedback", tags=["feedback"])

CATEGORIES = ("使用问题", "优化建议", "其他")
STATUSES = ("待处理", "已处理")


class FeedbackIn(BaseModel):
    category: str = "使用问题"
    content: str = ""
    page_path: str = ""
    contact: str = ""


class FeedbackReplyIn(BaseModel):
    status: str = "已处理"
    reply: str = ""


def _item(f: Feedback, users: dict) -> dict:
    u = users.get(f.created_by)
    ru = users.get(f.replied_by)
    return {
        "id": f.id,
        "category": f.category,
        "content": f.content,
        "page_path": f.page_path or "",
        "contact": f.contact or "",
        "status": f.status or "待处理",
        "reply": f.reply or "",
        "created_by": f.created_by,
        "created_by_name": (u.display_name or u.username) if u else "",
        "replied_by_name": (ru.display_name or ru.username) if ru else "",
        "replied_at": f.replied_at.isoformat() if f.replied_at else "",
        "created_at": f.created_at.isoformat() if f.created_at else "",
    }


@router.post("")
def submit_feedback(data: FeedbackIn,
                    user: User = Depends(get_current_user),
                    db: Session = Depends(get_db)):
    content = (data.content or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="反馈内容不能为空")
    category = (data.category or "").strip() or "使用问题"
    if category not in CATEGORIES:
        raise HTTPException(status_code=400,
                            detail=f"反馈类型只能是：{' / '.join(CATEGORIES)}")
    f = Feedback(category=category, content=content,
                 page_path=(data.page_path or "").strip()[:200],
                 contact=(data.contact or "").strip()[:100],
                 created_by=user.id, created_at=datetime.now())
    db.add(f)
    db.commit()
    return {"ok": True, "id": f.id}


@router.get("")
def list_feedback(status: str = None, keyword: str = None,
                  user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    q = db.query(Feedback)
    if user.role != "admin":
        q = q.filter(Feedback.created_by == user.id)
    if status:
        q = q.filter(Feedback.status == status)
    if keyword:
        kw = f"%{keyword}%"
        q = q.filter((Feedback.content.like(kw)) | (Feedback.contact.like(kw)) |
                     (Feedback.page_path.like(kw)))
    rows = q.order_by(Feedback.id.desc()).all()
    users = {u.id: u for u in db.query(User).all()}
    return [_item(f, users) for f in rows]


@router.put("/{feedback_id}")
def reply_feedback(feedback_id: int, data: FeedbackReplyIn,
                   admin: User = Depends(require_admin),
                   db: Session = Depends(get_db)):
    f = db.query(Feedback).filter(Feedback.id == feedback_id).first()
    if not f:
        raise HTTPException(status_code=404, detail="反馈记录不存在")
    status = (data.status or "").strip() or "已处理"
    if status not in STATUSES:
        raise HTTPException(status_code=400,
                            detail=f"反馈状态只能是：{' / '.join(STATUSES)}")
    f.status = status
    f.reply = data.reply or ""
    f.replied_by = admin.id
    f.replied_at = datetime.now()
    db.commit()
    return {"ok": True, "status": f.status}


@router.delete("/{feedback_id}")
def delete_feedback(feedback_id: int,
                    admin: User = Depends(require_admin),
                    db: Session = Depends(get_db)):
    f = db.query(Feedback).filter(Feedback.id == feedback_id).first()
    if not f:
        raise HTTPException(status_code=404, detail="反馈记录不存在")
    db.delete(f)
    db.commit()
    return {"ok": True}
