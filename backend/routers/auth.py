"""
Authentication endpoints.
"""
import hashlib
import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, status, Response, Request
import oracledb

from backend.core.database import get_db
import hmac
from typing import Optional

from pydantic import BaseModel, Field

from backend.core.security import (
    verify_password, create_access_token, create_refresh_token,
    get_current_user, check_rate_limit, hash_password, require_admin
)
from backend.core.config import settings
from backend.schemas.schemas import LoginRequest, TokenResponse, RefreshRequest, ChangePasswordRequest

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

# The refresh cookie must be scoped to where the browser actually calls
# refresh/logout: this router is mounted under API_PREFIX "/api/v1" in
# main.py. It used to be "/api/auth", so the browser never sent it and
# everyone was logged out when the 30-minute access key expired.
REFRESH_COOKIE_PATH = "/api/v1/auth"
OLD_REFRESH_COOKIE_PATH = "/api/auth"   # only to clear cookies set by the old code


@router.post("/login", response_model=TokenResponse)
async def login(
    req: LoginRequest,
    request: Request,
    response: Response,
    db: oracledb.AsyncConnection = Depends(get_db),
):
    ip = request.client.host if request.client else "unknown"

    # Rate limit by IP
    if not check_rate_limit(f"login:{ip}", settings.RATE_LIMIT_LOGIN, 60):
        raise HTTPException(status_code=429, detail="Too many login attempts. Try again in 1 minute.")

    # Fetch user
    cursor = db.cursor()
    await cursor.execute(
        """SELECT id, username, full_name, hashed_pw, role, is_active,
                  failed_logins, locked_until
           FROM users WHERE username = :1""",
        [req.username]
    )
    row = await cursor.fetchone()
    # Unknown user, deactivated account and wrong password all get the same
    # answer, so the login box can't be used to find out which usernames
    # exist. The real reason goes to the server log only.
    if not row:
        logger.warning(f"Login failed from {ip}: unknown username")
        raise HTTPException(status_code=401, detail="Invalid credentials")

    user_id, username, full_name, hashed_pw, role, is_active, failed_logins, locked_until = row

    # Check active
    if not is_active:
        logger.warning(f"Login failed from {ip}: user id {user_id} is deactivated")
        raise HTTPException(status_code=401, detail="Invalid credentials")

    # Check lockout
    if locked_until and datetime.now(timezone.utc) < locked_until.replace(tzinfo=timezone.utc):
        raise HTTPException(status_code=429, detail=f"Account locked. Try again later.")

    # Verify password
    if not verify_password(req.password, hashed_pw):
        new_fails = (failed_logins or 0) + 1
        lock_sql = ""
        if new_fails >= settings.MAX_LOGIN_ATTEMPTS:
            lock_until = datetime.now(timezone.utc) + timedelta(minutes=settings.LOCKOUT_MINUTES)
            lock_sql = f", locked_until = TO_TIMESTAMP('{lock_until.strftime('%Y-%m-%d %H:%M:%S')}', 'YYYY-MM-DD HH24:MI:SS')"

        await cursor.execute(
            f"UPDATE users SET failed_logins = :1 {lock_sql} WHERE id = :2",
            [new_fails, user_id]
        )
        await db.commit()
        logger.warning(f"Login failed from {ip}: wrong password for user id {user_id} ({new_fails} in a row)")
        raise HTTPException(status_code=401, detail="Invalid credentials")

    # Reset failed logins
    await cursor.execute(
        "UPDATE users SET failed_logins = 0, locked_until = NULL, last_login = SYSTIMESTAMP WHERE id = :1",
        [user_id]
    )

    # Create tokens
    token_data = {
        "sub": str(user_id),
        "username": username,
        "role": role,
        "name": full_name,
    }
    access_token = create_access_token(token_data)
    raw_refresh, hashed_refresh = create_refresh_token()
    refresh_expires = datetime.now(timezone.utc) + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)

    # Store refresh token
    ua = request.headers.get("user-agent", "")[:256]
    await cursor.execute(
        """INSERT INTO refresh_tokens (user_id, token_hash, expires_at, ip_address, user_agent)
           VALUES (:1, :2, TO_TIMESTAMP(:3,'YYYY-MM-DD HH24:MI:SS'), :4, :5)""",
        [user_id, hashed_refresh,
         refresh_expires.strftime("%Y-%m-%d %H:%M:%S"), ip, ua]
    )
    await db.commit()

    # Set HttpOnly cookie for refresh token
    response.set_cookie(
        key="refresh_token",
        value=raw_refresh,
        httponly=True,
        secure=settings.ENV == "production",
        samesite="strict",
        max_age=settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400,
        path=REFRESH_COOKIE_PATH,
    )
    response.delete_cookie("refresh_token", path=OLD_REFRESH_COOKIE_PATH)

    return TokenResponse(
        access_token=access_token,
        role=role,
        name=full_name,
        expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )


@router.post("/refresh", response_model=TokenResponse)
async def refresh(
    request: Request,
    response: Response,
    db: oracledb.AsyncConnection = Depends(get_db),
):
    raw_token = request.cookies.get("refresh_token")
    if not raw_token:
        raise HTTPException(status_code=401, detail="No refresh token")

    hashed = hashlib.sha256(raw_token.encode()).hexdigest()
    cursor = db.cursor()
    await cursor.execute(
        """SELECT rt.id, rt.user_id, rt.expires_at, rt.revoked,
                  u.username, u.full_name, u.role, u.is_active
           FROM refresh_tokens rt
           JOIN users u ON u.id = rt.user_id
           WHERE rt.token_hash = :1""",
        [hashed]
    )
    row = await cursor.fetchone()
    if not row:
        raise HTTPException(status_code=401, detail="Invalid refresh token")

    rt_id, user_id, expires_at, revoked, username, full_name, role, is_active = row

    if revoked or not is_active:
        raise HTTPException(status_code=401, detail="Token revoked")

    if datetime.now(timezone.utc) > expires_at.replace(tzinfo=timezone.utc):
        raise HTTPException(status_code=401, detail="Refresh token expired")

    # Rotate: revoke old, create new
    await cursor.execute("UPDATE refresh_tokens SET revoked = 1 WHERE id = :1", [rt_id])
    raw_new, hashed_new = create_refresh_token()
    new_expires = datetime.now(timezone.utc) + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    ip = request.client.host if request.client else "unknown"
    ua = request.headers.get("user-agent", "")[:256]
    await cursor.execute(
        """INSERT INTO refresh_tokens (user_id, token_hash, expires_at, ip_address, user_agent)
           VALUES (:1, :2, TO_TIMESTAMP(:3,'YYYY-MM-DD HH24:MI:SS'), :4, :5)""",
        [user_id, hashed_new, new_expires.strftime("%Y-%m-%d %H:%M:%S"), ip, ua]
    )
    await db.commit()

    token_data = {"sub": str(user_id), "username": username, "role": role, "name": full_name}
    access_token = create_access_token(token_data)

    response.set_cookie("refresh_token", raw_new, httponly=True,
                        secure=settings.ENV == "production", samesite="strict",
                        max_age=settings.REFRESH_TOKEN_EXPIRE_DAYS * 86400, path=REFRESH_COOKIE_PATH)

    return TokenResponse(access_token=access_token, role=role, name=full_name,
                         expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60)


@router.post("/logout")
async def logout(
    response: Response,
    request: Request,
    db: oracledb.AsyncConnection = Depends(get_db),
):
    # No access key required: logout must still revoke the refresh token and
    # clear the cookie after the 30-minute access key has expired. It only
    # ever revokes the token in the caller's own cookie.
    raw_token = request.cookies.get("refresh_token")
    if raw_token:
        hashed = hashlib.sha256(raw_token.encode()).hexdigest()
        cursor =  db.cursor()
        await cursor.execute(
            "UPDATE refresh_tokens SET revoked = 1 WHERE token_hash = :1",
            [hashed]
        )
        await db.commit()

    response.delete_cookie("refresh_token", path=REFRESH_COOKIE_PATH,
                           httponly=True, secure=settings.ENV == "production", samesite="strict")
    response.delete_cookie("refresh_token", path=OLD_REFRESH_COOKIE_PATH)
    return {"message": "Logged out"}


@router.post("/change-password")
async def change_password(
    data: ChangePasswordRequest,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    cursor =  db.cursor()
    await cursor.execute("SELECT hashed_pw FROM users WHERE id = :1", [int(current_user["id"])])
    row = await cursor.fetchone()
    if not row or not verify_password(data.current_password, row[0]):
        raise HTTPException(status_code=400, detail="Current password is incorrect")

    new_hash = hash_password(data.new_password)
    await cursor.execute("UPDATE users SET hashed_pw = :1, updated_at = SYSTIMESTAMP WHERE id = :2",
                         [new_hash, int(current_user["id"])])
    await db.commit()
    return {"message": "Password changed successfully"}


@router.get("/me")
async def get_me(current_user: dict = Depends(get_current_user)):
    return current_user


# ── Section passwords (Staff / Revenue / Reports / Attendance) ───────────
# These used to be plain text inside index.html. Now the page asks the
# server. Starting values come from .env (SECTION_PW_*); once the owner
# saves a new one it is stored bcrypt-hashed in SYSTEM_CONFIG and wins.
SECTIONS = {
    "staff": "SECTION_PW_STAFF",
    "revenue": "SECTION_PW_REVENUE",
    "reports": "SECTION_PW_REPORTS",
    "att": "SECTION_PW_ATTENDANCE",
}


def log_section_pw_config() -> None:
    """Called once at startup: name (never show) any missing starting password."""
    missing = [name for name in SECTIONS.values() if not getattr(settings, name)]
    if missing:
        logger.warning(f"Section password settings not set: {', '.join(missing)} "
                       "(those sections can only be opened after the owner saves a new password)")


class SectionCheck(BaseModel):
    section: str
    password: str = Field("", max_length=200)


class SectionPasswords(BaseModel):
    # Empty / missing = keep that section's current password.
    staff: Optional[str] = Field(None, max_length=200)
    revenue: Optional[str] = Field(None, max_length=200)
    reports: Optional[str] = Field(None, max_length=200)
    att: Optional[str] = Field(None, max_length=200)


@router.post("/section-check")
async def section_check(
    data: SectionCheck,
    request: Request,
    current_user: dict = Depends(get_current_user),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    ip = request.client.host if request.client else "unknown"
    if not check_rate_limit(f"section:{ip}", settings.RATE_LIMIT_LOGIN, 60):
        raise HTTPException(status_code=429, detail="Too many attempts. Try again in 1 minute.")
    key = SECTIONS.get(data.section)
    if key is None:
        raise HTTPException(status_code=400, detail="Unknown section")
    cursor = db.cursor()
    await cursor.execute("SELECT config_value FROM system_config WHERE config_key = :1", [key])
    row = await cursor.fetchone()
    if row and row[0]:
        ok = verify_password(data.password, row[0])
    else:
        expected = getattr(settings, key)
        ok = bool(expected) and hmac.compare_digest(data.password.encode(), expected.encode())
    if not ok:
        logger.warning(f"Wrong section password for '{data.section}' from {ip} (user id {current_user['id']})")
    return {"ok": ok}


@router.post("/section-passwords")
async def save_section_passwords(
    data: SectionPasswords,
    current_user: dict = Depends(require_admin),
    db: oracledb.AsyncConnection = Depends(get_db),
):
    """Owner only (admin role, checked here on the server)."""
    cursor = db.cursor()
    changed = []
    for section, key in SECTIONS.items():
        new_pw = getattr(data, section)
        if not new_pw:
            continue
        await cursor.execute(
            """MERGE INTO system_config t
               USING (SELECT :k AS config_key FROM dual) s
               ON (t.config_key = s.config_key)
               WHEN MATCHED THEN UPDATE SET config_value = :v, updated_by = :u, updated_at = SYSTIMESTAMP
               WHEN NOT MATCHED THEN INSERT (config_key, config_value, updated_by, updated_at)
                                     VALUES (:k, :v, :u, SYSTIMESTAMP)""",
            {"k": key, "v": hash_password(new_pw), "u": int(current_user["id"])}
        )
        changed.append(section)
    await db.commit()
    logger.info(f"Section passwords changed by user id {current_user['id']}: {changed}")
    return {"updated": changed}
