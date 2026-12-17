import os
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Cookie, Depends, HTTPException, status
from jose import JWTError, jwt
from passlib.context import CryptContext
from sqlalchemy.orm import Session

from database import get_db
from models import User

SECRET_KEY = os.getenv("JWT_SECRET_KEY", "dev-insecure-key-change-in-production")
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_HOURS = 8

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + (
        expires_delta or timedelta(hours=ACCESS_TOKEN_EXPIRE_HOURS)
    )
    to_encode["exp"] = expire
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)


def get_current_user(
    access_token: Optional[str] = Cookie(default=None),
    db: Session = Depends(get_db),
) -> User:
    exc = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Not authenticated",
    )
    if not access_token:
        raise exc
    try:
        payload = jwt.decode(access_token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id: str = payload.get("sub")
        if user_id is None:
            raise exc
    except JWTError:
        raise exc

    user = db.query(User).filter(User.id == int(user_id)).first()
    if user is None:
        raise exc
    if not getattr(user, "is_active", True):
        raise HTTPException(status_code=403, detail="Account has been deactivated. Contact admin.")
    if getattr(user, "is_suspended", False):
        until = getattr(user, "suspended_until", None)
        if until is None or until > datetime.utcnow():
            msg = (f"Account suspended until {until.strftime('%Y-%m-%d')}"
                   if until else "Account permanently banned.")
            raise HTTPException(status_code=403, detail=msg)
    return user


def get_optional_user(
    access_token: Optional[str] = Cookie(default=None),
    db: Session = Depends(get_db),
) -> Optional[User]:
    """Like get_current_user but returns None instead of raising 401."""
    if not access_token:
        return None
    try:
        payload = jwt.decode(access_token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id: str = payload.get("sub")
        if user_id is None:
            return None
        user = db.query(User).filter(User.id == int(user_id)).first()
    except Exception:
        return None
    if user is None or not getattr(user, "is_active", True):
        return None
    # A suspended or banned account sees only what any visitor sees.
    if getattr(user, "is_suspended", False):
        until = getattr(user, "suspended_until", None)
        if until is None or until > datetime.utcnow():
            return None
    return user


def require_admin(current_user: User = Depends(get_current_user)) -> User:
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )
    return current_user


def is_last_active_admin(db, user) -> bool:
    """True if `user` is the only active, unsuspended admin left — removing
    their admin rights or deactivating them would lock everyone out."""
    from models import User
    if user.role != "admin":
        return False
    others = db.query(User).filter(
        User.role == "admin", User.id != user.id,
        User.is_active == True,  # noqa: E712
    ).all()
    return not any(not getattr(u, "is_suspended", False) for u in others)
