"""Operator authentication endpoints."""

from __future__ import annotations

import hmac

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from bayaan_server.api.client_ip import client_ip
from bayaan_server.auth.admin_auth import verify_admin
from bayaan_server.config import Settings, get_settings
from bayaan_server.security import operator_tokens

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1)
    password: str = Field(..., min_length=1)


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in_hours: int
    username: str


class OperatorInfoResponse(BaseModel):
    username: str
    role: str = "operator"


@router.post("/login", response_model=LoginResponse)
async def login(req: LoginRequest, request: Request) -> LoginResponse:
    settings: Settings = getattr(
        getattr(request.app, "state", None), "settings", None
    ) or getattr(
        getattr(getattr(request.app, "state", None), "service", None), "settings", None
    ) or get_settings()

    state = getattr(request.app.state, "service", None)
    if state is not None:
        _ip = client_ip(request, settings.network.trusted_proxies)
        if not state.rate_limiter.check("admin", f"login:{_ip}"):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="rate limit exceeded",
            )
    # BUG-AUTH-004: compare UTF-8 bytes - hmac.compare_digest raises TypeError on
    # non-ASCII str, which turned a crafted username into a 500.
    _user_ok = hmac.compare_digest(
        req.username.encode("utf-8"), settings.auth.username.encode("utf-8")
    )
    _pass_ok = hmac.compare_digest(
        req.password.encode("utf-8"), settings.auth.password.encode("utf-8")
    )
    if not (_user_ok and _pass_ok):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        )

    token = operator_tokens.issue(settings.auth, req.username)
    return LoginResponse(
        access_token=token,
        token_type="bearer",
        expires_in_hours=settings.auth.token_ttl_hours,
        username=req.username,
    )


@router.get("/me", response_model=OperatorInfoResponse)
async def get_me(
    request: Request,
    is_admin: bool = Depends(verify_admin),
) -> OperatorInfoResponse:
    settings: Settings = getattr(
        getattr(request.app, "state", None), "settings", None
    ) or getattr(
        getattr(getattr(request.app, "state", None), "service", None), "settings", None
    ) or get_settings()
    return OperatorInfoResponse(username=settings.auth.username, role="operator")
