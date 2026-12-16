"""Tenant user lifecycle: invitations, login identities and password resets.

Invite and reset tokens are random, single-use and stored only as SHA-256
hashes. Passwords use the same PBKDF2 scheme as the legacy env-configured
local users. Persistent users are scoped to one tenant and carry a token
version so role changes, suspension and password resets invalidate existing
JWTs immediately.
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.business.email import queue_email
from app.business.errors import BusinessError
from app.business.models import BusinessUser, EmailOutbox, PasswordReset, UserInvite
from app.config import settings
from app.console.models import ConsoleStore
from app.security.auth import create_access_token, hash_password, verify_password

# Roles a customer tenant may assign. Platform staff roles (system_admin,
# sales, finance) are provisioned by the platform operator, never by a tenant.
TENANT_ROLES = (
    "tenant_admin",
    "operator",
    "store_manager",
    "operations_manager",
    "regional_manager",
)
USER_STATUSES = ("ACTIVE", "SUSPENDED", "DISABLED")
_EMAIL_RE = re.compile(r"^[^@\s\r\n]+@[^@\s\r\n]+\.[^@\s\r\n]+$")
MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 256


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def normalize_email(value: str) -> str:
    email = (value or "").strip().lower()
    if len(email) > 255 or not _EMAIL_RE.match(email):
        raise BusinessError(422, "A valid email address is required")
    return email


def _clean_name(value: str) -> str:
    name = (value or "").strip()
    if not name or len(name) > 255:
        raise BusinessError(422, "A contact name is required (1-255 characters)")
    return name


def _min_password_length() -> int:
    return max(8, int(settings.MIN_PASSWORD_LENGTH))


def _validate_password(password: str) -> None:
    min_length = _min_password_length()
    if not isinstance(password, str) or len(password) < min_length:
        raise BusinessError(422, f"Password must be at least {min_length} characters")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise BusinessError(422, f"Password must be at most {MAX_PASSWORD_LENGTH} characters")


def hash_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def _link(kind: str, token: str) -> str:
    base = (settings.PUBLIC_APP_URL or "http://localhost:8000").rstrip("/")
    return f"{base}/console?{kind}={token}"


def _invite_body(invite: UserInvite, link: str) -> str:
    return (
        f"Hello {invite.name},\n\n"
        f"You have been invited to VE-JIT as {invite.role}.\n\n"
        f"Accept the invitation and set your password here:\n\n{link}\n\n"
        f"This link expires in {max(1, settings.INVITE_TTL_DAYS)} day(s)."
    )


def user_to_dict(user: BusinessUser) -> dict:
    return {
        "id": user.id,
        "tenant_id": user.tenant_id,
        "email": user.email,
        "name": user.name,
        "role": user.role,
        "status": user.status,
        "stores": json.loads(user.stores) if user.stores else [],
        "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
        "created_at": user.created_at.isoformat() if user.created_at else None,
        "updated_at": user.updated_at.isoformat() if user.updated_at else None,
    }


def invite_to_dict(invite: UserInvite, *, now: datetime | None = None) -> dict:
    current = now or utcnow()
    expires = _as_utc(invite.expires_at)
    return {
        "id": invite.id,
        "tenant_id": invite.tenant_id,
        "email": invite.email,
        "name": invite.name,
        "role": invite.role,
        "stores": json.loads(invite.stores) if invite.stores else [],
        "invited_by": invite.invited_by,
        "expires_at": invite.expires_at.isoformat() if invite.expires_at else None,
        "expired": bool(expires and expires <= current),
        "accepted": invite.accepted_at is not None,
        "created_at": invite.created_at.isoformat() if invite.created_at else None,
    }


def _resolve_stores(
    db: Session,
    tenant_id: str,
    role: str,
    stores: list[str] | None,
) -> list[str]:
    rows = (
        db.query(ConsoleStore)
        .filter(ConsoleStore.tenant_id == tenant_id)
        .order_by(ConsoleStore.id.asc())
        .all()
    )
    known = {row.store_id for row in rows}
    if stores is None:
        cleaned: list[str] = []
    else:
        cleaned = []
        for raw in stores:
            store_id = str(raw).strip()
            if store_id and store_id not in cleaned:
                cleaned.append(store_id)
    if not cleaned:
        if role == "tenant_admin":
            return [row.store_id for row in rows]
        raise BusinessError(422, "At least one store must be assigned")
    unknown = [store_id for store_id in cleaned if store_id not in known]
    if unknown:
        raise BusinessError(422, f"Store(s) are not part of tenant {tenant_id!r}: {', '.join(unknown)}")
    return cleaned


def find_business_user_by_email(db: Session, email: str) -> BusinessUser | None:
    normalized = (email or "").strip().lower()
    if not normalized:
        return None
    return (
        db.query(BusinessUser)
        .filter(func.lower(BusinessUser.email) == normalized)
        .first()
    )


def login_business_user(db: Session, email: str, password: str) -> tuple[BusinessUser, str]:
    user = find_business_user_by_email(db, email)
    if user is None:
        raise BusinessError(401, "Invalid credentials")
    if (
        user.status != "ACTIVE"
        or not user.password_hash
        or not verify_password(password, user.password_hash)
    ):
        raise BusinessError(401, "Invalid credentials")
    user.last_login_at = utcnow()
    db.flush()
    return user, business_user_token(user)


def business_user_token(user: BusinessUser) -> str:
    stores = json.loads(user.stores) if user.stores else []
    return create_access_token(
        subject=user.email,
        role=user.role,
        tenants=[user.tenant_id],
        stores=stores,
        extra_claims={
            "vejit_uid": user.id,
            "vejit_tv": int(user.token_version or 1),
        },
    )


def invite_user(
    db: Session,
    *,
    tenant_id: str,
    email: str,
    name: str,
    role: str,
    stores: list[str] | None,
    invited_by: str,
) -> tuple[UserInvite, EmailOutbox]:
    normalized_email = normalize_email(email)
    clean_name = _clean_name(name)
    clean_role = (role or "").strip()
    if clean_role not in TENANT_ROLES:
        raise BusinessError(422, f"Role must be one of: {', '.join(TENANT_ROLES)}")
    resolved_stores = _resolve_stores(db, tenant_id, clean_role, stores)
    if find_business_user_by_email(db, normalized_email) is not None:
        raise BusinessError(409, "An account already exists for this email")

    now = utcnow()
    pending = (
        db.query(UserInvite)
        .filter(
            func.lower(UserInvite.email) == normalized_email,
            UserInvite.accepted_at.is_(None),
        )
        .all()
    )
    for old in pending:
        if _as_utc(old.expires_at) is None or _as_utc(old.expires_at) > now:
            old.expires_at = now

    token = secrets.token_urlsafe(32)
    invite = UserInvite(
        token_hash=hash_token(token),
        tenant_id=tenant_id,
        email=normalized_email,
        name=clean_name,
        role=clean_role,
        stores=json.dumps(resolved_stores),
        invited_by=invited_by,
        expires_at=now + timedelta(days=max(1, settings.INVITE_TTL_DAYS)),
    )
    db.add(invite)
    db.flush()
    try:
        outbox = queue_email(
            db,
            to_email=normalized_email,
            subject="You're invited to VE-JIT",
            text_body=_invite_body(invite, _link("invite", token)),
            kind="user_invite",
        )
    except ValueError as exc:
        raise BusinessError(422, str(exc)) from exc
    return invite, outbox


def resend_invite(
    db: Session,
    invite: UserInvite,
    *,
    invited_by: str,
) -> tuple[UserInvite, EmailOutbox]:
    if invite.accepted_at is not None:
        raise BusinessError(409, "Invitation has already been accepted")
    now = utcnow()
    token = secrets.token_urlsafe(32)
    invite.token_hash = hash_token(token)
    invite.expires_at = now + timedelta(days=max(1, settings.INVITE_TTL_DAYS))
    invite.invited_by = invited_by
    db.flush()
    try:
        outbox = queue_email(
            db,
            to_email=invite.email,
            subject="Your VE-JIT invitation",
            text_body=_invite_body(invite, _link("invite", token)),
            kind="user_invite",
        )
    except ValueError as exc:
        raise BusinessError(422, str(exc)) from exc
    return invite, outbox


def delete_pending_invite(db: Session, invite: UserInvite) -> None:
    if invite.accepted_at is not None:
        raise BusinessError(409, "Accepted invitations cannot be deleted")
    db.delete(invite)
    db.flush()


def accept_invite(db: Session, token: str, password: str) -> BusinessUser:
    _validate_password(password)
    row = (
        db.query(UserInvite)
        .filter(UserInvite.token_hash == hash_token((token or "").strip()))
        .first()
    )
    now = utcnow()
    expires = _as_utc(row.expires_at) if row is not None else None
    if row is None or row.accepted_at is not None or expires is None or expires <= now:
        raise BusinessError(400, "Invalid or expired invitation token")
    if row.role not in TENANT_ROLES:
        raise BusinessError(400, "Invitation role is no longer valid")
    if find_business_user_by_email(db, row.email) is not None:
        raise BusinessError(409, "An account already exists for this email")
    stores = json.loads(row.stores) if row.stores else []
    known = {
        store_id
        for (store_id,) in db.query(ConsoleStore.store_id)
        .filter(ConsoleStore.tenant_id == row.tenant_id)
        .all()
    }
    valid_stores = [store_id for store_id in stores if store_id in known]
    if not valid_stores and row.role != "tenant_admin":
        raise BusinessError(400, "Invitation store scope is no longer valid")
    user = BusinessUser(
        tenant_id=row.tenant_id,
        email=row.email.lower(),
        name=row.name,
        role=row.role,
        password_hash=hash_password(password),
        status="ACTIVE",
        stores=json.dumps(valid_stores),
        token_version=1,
        last_login_at=now,
    )
    db.add(user)
    row.accepted_at = now
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise BusinessError(409, "An account already exists for this email") from exc
    return user


def request_password_reset(db: Session, email: str) -> tuple[PasswordReset, EmailOutbox] | None:
    try:
        normalized = normalize_email(email)
    except BusinessError:
        return None
    user = find_business_user_by_email(db, normalized)
    if user is None or user.status != "ACTIVE":
        return None
    now = utcnow()
    previous = (
        db.query(PasswordReset)
        .filter(PasswordReset.user_id == user.id, PasswordReset.used_at.is_(None))
        .all()
    )
    for row in previous:
        row.used_at = now
    token = secrets.token_urlsafe(32)
    reset = PasswordReset(
        token_hash=hash_token(token),
        user_id=user.id,
        expires_at=now + timedelta(minutes=max(1, settings.PASSWORD_RESET_TTL_MINUTES)),
    )
    db.add(reset)
    db.flush()
    try:
        outbox = queue_email(
            db,
            to_email=user.email,
            subject="Reset your VE-JIT password",
            text_body=(
                f"Hello {user.name},\n\n"
                f"Use the link below to set a new password. It expires in "
                f"{max(1, settings.PASSWORD_RESET_TTL_MINUTES)} minutes:\n\n"
                f"{_link('reset', token)}\n\n"
                "If you did not request this, you can ignore this message."
            ),
            kind="password_reset",
        )
    except ValueError as exc:
        raise BusinessError(422, str(exc)) from exc
    return reset, outbox


def reset_password(db: Session, token: str, new_password: str) -> BusinessUser:
    _validate_password(new_password)
    row = (
        db.query(PasswordReset)
        .filter(PasswordReset.token_hash == hash_token((token or "").strip()))
        .first()
    )
    now = utcnow()
    expires = _as_utc(row.expires_at) if row is not None else None
    if (
        row is None
        or row.used_at is not None
        or expires is None
        or expires <= now
    ):
        raise BusinessError(400, "Invalid or expired password reset token")
    user = db.get(BusinessUser, row.user_id)
    if user is None or user.status != "ACTIVE":
        raise BusinessError(400, "Invalid or expired password reset token")
    user.password_hash = hash_password(new_password)
    user.token_version = int(user.token_version or 1) + 1
    row.used_at = now
    others = (
        db.query(PasswordReset)
        .filter(
            PasswordReset.user_id == user.id,
            PasswordReset.id != row.id,
            PasswordReset.used_at.is_(None),
        )
        .all()
    )
    for other in others:
        other.used_at = now
    db.flush()
    return user


def update_business_user(
    db: Session,
    user: BusinessUser,
    *,
    role: str | None = None,
    stores: list[str] | None = None,
    status: str | None = None,
) -> BusinessUser:
    current_stores = json.loads(user.stores) if user.stores else []
    new_role = user.role if role is None else str(role).strip()
    if new_role not in TENANT_ROLES:
        raise BusinessError(422, f"Role must be one of: {', '.join(TENANT_ROLES)}")
    new_status = user.status if status is None else str(status).strip().upper()
    if new_status not in USER_STATUSES:
        raise BusinessError(422, f"Status must be one of: {', '.join(USER_STATUSES)}")
    new_stores = current_stores
    if stores is not None:
        new_stores = _resolve_stores(db, user.tenant_id, new_role, stores)

    loses_admin = user.role == "tenant_admin" and user.status == "ACTIVE" and (
        new_role != "tenant_admin" or new_status != "ACTIVE"
    )
    if loses_admin:
        other_admins = (
            db.query(BusinessUser)
            .filter(
                BusinessUser.tenant_id == user.tenant_id,
                BusinessUser.role == "tenant_admin",
                BusinessUser.status == "ACTIVE",
                BusinessUser.id != user.id,
            )
            .count()
        )
        if other_admins == 0:
            raise BusinessError(409, "At least one active tenant_admin must remain")

    changed = False
    if new_role != user.role:
        user.role = new_role
        changed = True
    if new_stores != current_stores:
        user.stores = json.dumps(new_stores)
        changed = True
    if new_status != user.status:
        user.status = new_status
        changed = True
    if changed:
        user.token_version = int(user.token_version or 1) + 1
        db.flush()
    return user


def list_tenant_users(db: Session, tenant_id: str) -> list[BusinessUser]:
    return (
        db.query(BusinessUser)
        .filter(BusinessUser.tenant_id == tenant_id)
        .order_by(BusinessUser.id.asc())
        .all()
    )


def pending_invites_for_tenant(db: Session, tenant_id: str) -> list[UserInvite]:
    return (
        db.query(UserInvite)
        .filter(UserInvite.tenant_id == tenant_id, UserInvite.accepted_at.is_(None))
        .order_by(UserInvite.id.desc())
        .all()
    )


def list_platform_outbox(db: Session, limit: int = 100) -> list[EmailOutbox]:
    return (
        db.query(EmailOutbox)
        .order_by(EmailOutbox.id.desc())
        .limit(max(1, min(limit, 500)))
        .all()
    )
