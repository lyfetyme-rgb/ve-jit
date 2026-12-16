"""Authentication endpoints and self-service account flows.

Legacy env-configured local users still work for the hosted demo. Persistent
customer users created by invitations authenticate against the business
database and receive tokens carrying account id + token version. Invitation
acceptance and password reset are public but single-use and rate-limited.
"""

import json
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy import inspect
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.business.email import deliver_outbox_message
from app.business.models import BusinessUser
from app.business.users import (
    accept_invite,
    business_user_token,
    find_business_user_by_email,
    login_business_user,
    request_password_reset,
    reset_password,
)
from app.config import settings
from app.db.database import get_db
from app.schemas.auth import (
    AcceptInviteRequest,
    ForgotPasswordRequest,
    LoginRequest,
    ResetPasswordRequest,
    TokenResponse,
)
from app.security.auth import create_access_token, verify_password
from app.security.principal import Principal, get_current_principal

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])

_GENERIC_FORGOT = "If that email matches an active account, a password reset link has been sent."


def _local_users() -> list[dict[str, Any]]:
    raw = (settings.LOCAL_USERS_JSON or "").strip()
    if not raw:
        return []
    try:
        users = json.loads(raw)
    except ValueError as exc:
        raise HTTPException(status_code=503, detail="LOCAL_USERS_JSON is not valid JSON") from exc
    if not isinstance(users, list):
        raise HTTPException(status_code=503, detail="LOCAL_USERS_JSON must be a JSON array")
    return [u for u in users if isinstance(u, dict)]


def _has_business_users_table(db: Session) -> bool:
    try:
        return inspect(db.get_bind()).has_table(BusinessUser.__tablename__)
    except SQLAlchemyError:
        return False


@router.post("/login", response_model=TokenResponse)
def login(payload: LoginRequest, db: Session = Depends(get_db)) -> TokenResponse:
    if settings.AUTH_MODE.strip().lower() == "oidc":
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="This deployment authenticates through the configured OIDC provider",
        )

    # Persistent invited customer accounts take precedence over legacy env
    # users. If the email belongs to a persistent account, a wrong password
    # must never fall through to a different user directory entry.
    if _has_business_users_table(db):
        user = find_business_user_by_email(db, payload.username)
        if user is not None:
            _user, token = login_business_user(db, user.email, payload.password)
            db.commit()
            return TokenResponse(access_token=token)

    users = _local_users()
    if not users:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Local login is not configured. Set LOCAL_USERS_JSON or use OIDC.",
        )

    match = next((u for u in users if str(u.get("username")) == payload.username), None)
    stored_hash = str((match or {}).get("password_hash") or "")
    if not match or not stored_hash or not verify_password(payload.password, stored_hash):
        # Same generic response for unknown user and wrong password.
        raise HTTPException(status_code=401, detail="Invalid credentials")

    role = str(match.get("role") or "")
    tenants = match.get("tenants") or []
    stores = match.get("stores") or []
    if not isinstance(tenants, list) or not isinstance(stores, list):
        raise HTTPException(status_code=503, detail="Malformed local user record")

    token = create_access_token(
        subject=payload.username,
        role=role,
        tenants=[str(t) for t in tenants],
        stores=[str(s) for s in stores],
    )
    return TokenResponse(access_token=token)


@router.post("/invites/accept", response_model=TokenResponse)
def accept_invitation(
    payload: AcceptInviteRequest,
    db: Session = Depends(get_db),
) -> TokenResponse:
    if settings.AUTH_MODE.strip().lower() != "local":
        raise HTTPException(
            status_code=503,
            detail="Invitation acceptance is only available with local authentication",
        )
    user = accept_invite(db, payload.token, payload.password)
    db.commit()
    db.refresh(user)
    return TokenResponse(access_token=business_user_token(user))


@router.post("/password/forgot", status_code=202)
def forgot_password(
    payload: ForgotPasswordRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    if settings.AUTH_MODE.strip().lower() != "local":
        raise HTTPException(
            status_code=503,
            detail="Password reset is only available with local authentication",
        )
    queued_id = None
    # Never reveal whether an account exists or is active.
    result = request_password_reset(db, payload.email)
    if result is not None:
        _reset, outbox = result
        db.commit()
        queued_id = outbox.id
        background_tasks.add_task(deliver_outbox_message, queued_id, db.get_bind())
    return {"message": _GENERIC_FORGOT}


@router.post("/password/reset")
def complete_password_reset(
    payload: ResetPasswordRequest,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    if settings.AUTH_MODE.strip().lower() != "local":
        raise HTTPException(
            status_code=503,
            detail="Password reset is only available with local authentication",
        )
    reset_password(db, payload.token, payload.new_password)
    db.commit()
    return {"status": "password_updated"}


@router.get("/me")
def me(principal: Principal = Depends(get_current_principal)) -> dict[str, Any]:
    """Identity and effective permissions derived only from the verified token."""
    tenant_list = sorted(principal.tenants)
    return {
        "subject": principal.subject,
        "role": principal.role,
        "auth_mode": principal.auth_mode,
        "permissions": sorted(principal.permissions),
        "tenants": tenant_list,
        "tenant_id": tenant_list[0] if len(tenant_list) == 1 else None,
        "stores": sorted(principal.stores),
    }
