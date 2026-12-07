"""
Password hashing and JWT token handling for agent login.

Why hash the password at all, for a small set of accounts: the hash
(not the plain password) lives in .env / the database. If either ever
leaks (committed by accident, server compromised), a hash can't be
reversed into the original password — a plaintext password sitting in
a config file could be, trivially, by anyone who reads it.
"""

from __future__ import annotations

import datetime
import bcrypt
import jwt
from jwt.exceptions import PyJWTError as JWTError

from app.config import settings


def hash_password(plain_password: str) -> str:
    password_bytes = plain_password.encode('utf-8')
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(password_bytes, salt).decode('utf-8')


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify only against the hash belonging to this account/key."""
    password_bytes = plain_password.encode('utf-8')
    try:
        hashed_bytes = hashed_password.encode('utf-8')
        return bcrypt.checkpw(password_bytes, hashed_bytes)
    except (ValueError, TypeError):
        return False


def create_access_token(subject: str, token_version: int, tenant_id: str | None = None) -> str:
    expire = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(
        minutes=settings.jwt_expire_minutes
    )
    payload = {"sub": subject, "exp": expire, "tv": token_version, "typ": "agent"}
    if tenant_id:
        payload["tid"] = tenant_id
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def decode_access_token(token: str) -> dict | None:
    try:
        payload = jwt.decode(token, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])
        if payload.get("typ", "agent") != "agent":   # a customer token must never act as an agent token
            return None
        return {"sub": payload.get("sub"), "tv": payload.get("tv"), "tid": payload.get("tid")}
    except JWTError:
        return None


def create_session_token(session_id: str, tenant_id: str = "wrennon") -> str:
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    expire = now + datetime.timedelta(hours=settings.customer_session_ttl_hours)
    payload = {"session_id": session_id, "exp": expire, "iat": now, "typ": "customer", "tid": tenant_id}
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


def decode_session_token(token: str) -> str | None:
    try:
        payload = jwt.decode(token, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])
        if payload.get("typ", "customer") != "customer":
            return None
        return payload.get("session_id")
    except JWTError:
        return None

def decode_session_claims(token: str) -> dict | None:
    """Like decode_session_token but also returns the tenant the token was minted for."""
    sid = decode_session_token(token)
    if not sid:
        return None
    try:
        payload = jwt.decode(token, settings.jwt_secret_key, algorithms=[settings.jwt_algorithm])
    except JWTError:
        return None
    from app.db.tenancy import DEFAULT_TENANT_ID, canonical_tenant_id
    tid = canonical_tenant_id(payload.get("tid") or DEFAULT_TENANT_ID)
    return {"session_id": sid, "tenant_id": tid}
