"""Authentication endpoints (/api/auth)."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from ..auth import create_access_token, get_current_user, verify_password
from ..config import settings
from ..database import get_db
from ..models import InfrastructureAction, User
from ..schemas import LoginRequest, LoginResponse, UserOut
from ..services.account_secrets import CURRENT_ACCOUNTS, resolve_account_passwords

router = APIRouter(prefix="/api/auth", tags=["Authentication"])


@router.get("/demo-accounts", response_model=None)
def demo_accounts() -> dict:
    """Expose the generated demo credentials for one-click sign-in. Disabled in production."""
    if settings.env.strip().lower() == "production":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Demo accounts are disabled in production")
    passwords = resolve_account_passwords()
    return {
        "accounts": [
            {
                "username": account["username"],
                "password": passwords.get(account["username"], ""),
                "role": account["role"],
                "full_name": account["full_name"],
            }
            for account in CURRENT_ACCOUNTS
        ]
    }


@router.post("/login", response_model=LoginResponse)
def login(payload: LoginRequest, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.username == payload.username).first()
    if not user or not verify_password(payload.password, user.hashed_password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid username or password")
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="User account is disabled")

    user.last_login_at = datetime.now(timezone.utc)
    db.add(
        InfrastructureAction(
            action_type="auth_login",
            actor=user.username,
            target_resource="control_plane",
            command="POST /api/auth/login",
            result=f"Authenticated as {user.role}",
            status="success",
            duration_ms=12.0,
        )
    )
    db.commit()
    db.refresh(user)
    return LoginResponse(access_token=create_access_token(user), user=UserOut.model_validate(user))


@router.get("/me", response_model=UserOut)
def me(current_user: User = Depends(get_current_user)):
    return UserOut.model_validate(current_user)
