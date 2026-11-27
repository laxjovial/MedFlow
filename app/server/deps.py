"""FastAPI dependencies: authentication and service wiring.

Every route receives fully constructed services bound to the requesting
user's identity, so business code never parses headers or touches raw
connection state.
"""

from __future__ import annotations

from fastapi import Depends, HTTPException, Request

from app.errors import AuthorizationError, NotFoundError
from app.server.tokens import TokenError, verify
from app.server.session_registry import SessionRegistry
from app.server.cookie_sessions import SESSION_COOKIE, is_web_session_request, require_cookie_csrf
from app.services.patients import PatientService
from app.services.records import RecordsService, TemplateService
from app.services.reports import ReportsService
from app.services.security import permissions_for
from app.utils.dates import to_iso, utcnow


def current_user(request: Request) -> dict:
    """Validate a bearer or explicitly opted-in browser cookie session.

    Permissions are resolved from the database on every request (not baked
    into the token), so a role change applies immediately, a deactivated
    account loses access instantly, and an expired temporary account is
    cut off mid-session rather than at next login.
    """
    auth = request.headers.get("Authorization", "")
    # Explicit bearer credentials take precedence; invalid bearer never falls
    # back to ambient cookies.
    if auth:
        if not auth.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Invalid authorization scheme")
        token = auth.removeprefix("Bearer ").strip()
        try:
            payload = verify(token, request.app.state.token_secret)
        except TokenError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
    elif is_web_session_request(request):
        token = request.cookies.get(SESSION_COOKIE, "")
        if not token:
            raise HTTPException(status_code=401, detail="Missing browser session")
        require_cookie_csrf(request, token)
        try:
            payload = verify(token, request.app.state.token_secret)
        except TokenError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
    else:
        raise HTTPException(status_code=401, detail="Missing bearer token")

    # Tokens without a persisted jti are legacy pre-registry credentials and
    # are intentionally rejected after the session-registry migration.
    jti = payload.get("jti")
    registry = SessionRegistry(request.app.state.repos["users"].db)
    session = registry.get(jti) if jti else None
    if not session or session["revoked_at"] is not None or int(session["expires_at"]) < int(__import__("time").time()):
        raise HTTPException(status_code=401, detail="Session is revoked or expired")
    if int(session["user_id"]) != int(payload.get("sub", 0)):
        raise HTTPException(status_code=401, detail="Session identity mismatch")
    bound_device = session.get("device_id")
    if session.get("client_type") == "desktop":
        if not bound_device:
            raise HTTPException(status_code=401, detail="Desktop device binding is invalid")
        device_row = request.app.state.repos["users"].db.execute(
            "SELECT owner_user_id, revoked_at FROM devices WHERE device_id = ?",
            (bound_device,),
        ).fetchone()
        if (not device_row or device_row["revoked_at"] is not None
                or (device_row["owner_user_id"] is not None
                    and int(device_row["owner_user_id"]) != int(session["user_id"]))):
            raise HTTPException(
                status_code=401,
                detail={"code": "DEVICE_REVOKED", "message": "Workstation is revoked or no longer assigned to this account"}
            )

    user_id = int(payload.get("sub", 0))
    user = request.app.state.repos["users"].get(user_id)
    if not user or not user.active:
        registry.revoke_user(user_id)
        raise HTTPException(status_code=401, detail="Account is inactive")
    if user.is_expired(to_iso(utcnow())):
        registry.revoke_user(user_id)
        raise HTTPException(status_code=401, detail="Temporary access has expired")
    return {
        "sub": user.user_id,
        "username": user.username,
        "display_name": user.display_name,
        "role": user.role,
        "remember": bool(payload.get("remember")),
        "jti": jti,
        "client_type": session["client_type"],
        "device_id": bound_device,
        "token_expires_at": int(payload.get("exp", 0)),
        "temporary": user.role == "temporary",
        "scope_patient_ids": user.scoped_patient_ids() if user.role == "temporary" else None,
        "expires_at": user.expires_at,
        "permissions": sorted(permissions_for(user.role)),
    }


def require(user: dict, permission: str) -> None:
    """403 unless the user's live role carries the permission."""
    if permission not in set(user.get("permissions", [])):
        raise HTTPException(
            status_code=403,
            detail=f"Role '{user.get('role')}' lacks '{permission}'",
        )


def _actor(user: dict) -> str:
    return user.get("username") or "unknown"


def _device(request: Request) -> str:
    return request.app.state.config.device_id if request.app.state.config else "server"


def get_patient_service(request: Request, user=Depends(current_user)) -> PatientService:
    return PatientService(
        request.app.state.repos, actor=_actor(user), device_id=_device(request),
        temporary_user=request.app.state.repos["users"].get(user["sub"])
        if user.get("temporary") else None,
    )


def get_records_service(request: Request, user=Depends(current_user)) -> RecordsService:
    return RecordsService(
        request.app.state.repos, actor=_actor(user), device_id=_device(request)
    )


def get_template_service(request: Request, user=Depends(current_user)) -> TemplateService:
    return TemplateService(request.app.state.repos, actor=_actor(user))


def get_onboarding_service(request: Request, user=Depends(current_user)):
    from app.services.onboarding import OnboardingService
    return OnboardingService(request.app.state.repos, actor=_actor(user))


def get_reports_service(request: Request, user=Depends(current_user)) -> ReportsService:
    return ReportsService(request.app.state.repos)
