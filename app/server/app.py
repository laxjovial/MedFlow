"""FastAPI application factory: one codebase, two faces.

The API exposes exactly the service layer the desktop UI binds to — no
parallel logic. Permission checks use the same vocabulary as the desktop
menus, so a role change reshapes both faces at once.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.runtime_config import Config, SessionConfig
from app.errors import (
    MedFlowError,
    NotFoundError,
    ValidationError,
)
from app.server.deps import (
    current_user,
    get_onboarding_service,
    get_patient_service,
    get_records_service,
    get_reports_service,
    get_template_service,
    require,
)
from app.server.pairing import PairingError, pairing
from app.server.rate_limit import SlidingWindowRateLimiter
from app.server import sessions as sessions_policy
from app.server.tokens import issue, verify
from app.server.session_registry import SessionRegistry
from app.server.cookie_sessions import is_web_session_request, set_browser_session, clear_browser_session
from app.services.offsite import (
    OffsiteBackupService,
    OffsiteError,
    load_keys,
    save_keys,
)

OPENAPI_METADATA = dict(
    title="MedFlow API",
    description=(
        "Local-first clinic management: patients, clinical records, "
        "appointments, reports, exports, and sync."
    ),
    version="1.0.0",
)


# ---------------------------------------------------------------------------
# request models


class LoginRequest(BaseModel):
    username: str
    password: str
    remember: bool = False   # "keep me signed in"


class SignupRequest(BaseModel):
    username: str
    display_name: str
    password: str
    email: str | None = None
    invite_code: str | None = None  # staff invite: account starts pending


class GoogleLoginRequest(BaseModel):
    id_token: str
    remember: bool = False


class PairingStart(BaseModel):
    """Body for creating a one-time desktop pairing code."""

    label: str = "Desktop workstation"


class PairingRedeem(BaseModel):
    """Body for redeeming a pairing code (desktop side)."""

    code: str
    device_id: str


class AutomationRuleIn(BaseModel):
    name: str
    fact: str
    operator: str
    threshold: float
    action: str


class SessionPolicyIn(BaseModel):
    """Admin-settable session lifetimes (all optional, partial updates)."""

    token_ttl_hours: int | None = None
    remember_me_days: int | None = None
    sliding_refresh: bool | None = None
    logouts_enabled: bool | None = None


class UnitRename(BaseModel):
    name: str


class CloudBackupIn(BaseModel):
    """Off-site backup settings; credential fields are write-only."""

    enabled: bool | None = None
    provider: str | None = None          # none | s3 | webdav
    endpoint: str | None = None
    bucket: str | None = None
    prefix: str | None = None
    region: str | None = None
    auto_upload: bool | None = None
    keep_last_uploads: int | None = None
    access_key_id: str | None = None
    secret_access_key: str | None = None
    username: str | None = None
    password: str | None = None


class CloudPassphrase(BaseModel):
    passphrase: str


class TempUserRequest(BaseModel):
    label: str
    hours: float = 24
    patient_ids: list[int] = []


class PatientCreate(BaseModel):
    name: str
    age: int | None = None
    sex: str | None = None
    date_of_birth: str | None = None
    phone: str | None = None
    email: str | None = None
    address: str | None = None
    blood_pressure: str | None = None
    heart_rate: int | None = None
    weight: float | None = None
    medical_history: str | None = None
    diagnosis: str | None = None
    notes: str | None = None
    department_id: str | int | None = None
    department: str | None = None


class PatientUpdate(BaseModel):
    name: str | None = None
    age: int | None = None
    sex: str | None = None
    date_of_birth: str | None = None
    phone: str | None = None
    email: str | None = None
    address: str | None = None
    blood_pressure: str | None = None
    heart_rate: int | None = None
    weight: float | None = None
    medical_history: str | None = None
    diagnosis: str | None = None
    notes: str | None = None
    department_id: str | int | None = None
    department: str | None = None


class VitalsCreate(BaseModel):
    blood_pressure: str | None = None
    heart_rate: int | None = None
    temperature_c: float | None = None
    respiratory_rate: int | None = None
    oxygen_saturation: float | None = None


class DiagnosisCreate(BaseModel):
    description: str
    code: str | None = None
    status: str = "active"


class MedicationCreate(BaseModel):
    name: str
    dose: str | None = None
    route: str | None = None
    frequency: str | None = None


class AllergyCreate(BaseModel):
    substance: str
    reaction: str | None = None
    severity: str = "unknown"


class LabResultCreate(BaseModel):
    panel: str
    analyte: str
    value: str | None = None
    unit: str | None = None
    reference_range: str | None = None
    flag: str = "normal"


class NoteCreate(BaseModel):
    body: str
    category: str = "progress"


class AppointmentCreate(BaseModel):
    scheduled_at: str                  # "YYYY-MM-DDTHH:MM"
    provider: str | None = None
    reason: str | None = None
    duration_minutes: int = 30


class AppointmentStatus(BaseModel):
    status: str


class UnitCreate(BaseModel):
    name: str
    kind: str = "department"
    parent_id: int | None = None


class UserCreate(BaseModel):
    username: str
    display_name: str
    password: str
    role: str
    unit_id: int | None = None
    job_title: str | None = None
    phone: str | None = None


class ImportRows(BaseModel):
    """Bulk patient import: rows of the same fields as the patient form."""

    rows: list[dict[str, str]]
    skip_invalid: bool = True


class UserPatch(BaseModel):
    active: bool | None = None
    role: str | None = None
    password: str | None = None
    display_name: str | None = None
    job_title: str | None = None
    phone: str | None = None
    unit_id: int | None = None


class SyncPush(BaseModel):
    device_id: str
    change_id: str | None = None
    batch_id: str | None = None
    sent_at: str | None = None
    patients: list[dict] = []


# ---------------------------------------------------------------------------
# error translation


def error_handler(request: Request, exc: MedFlowError) -> JSONResponse:
    from app.errors import AuthorizationError
    if isinstance(exc, NotFoundError):
        status = 404
    elif isinstance(exc, ValidationError):
        status = 422
    elif isinstance(exc, AuthorizationError):
        status = 403
    else:
        status = 400
    detail: dict = {"message": exc.message}
    if isinstance(exc, ValidationError):
        detail["fields"] = exc.errors
    return JSONResponse(status_code=status, content={"error": detail})


# ---------------------------------------------------------------------------
# factory


def create_app(config: Config | None = None, db=None, repos=None,
               google_client_id: str | None = None) -> FastAPI:
    app = FastAPI(**OPENAPI_METADATA)
    app.state.config = config
    app.state.db = db
    app.state.repos = repos
    app.state.google_client_id = google_client_id
    # Process-local protection for single-instance deployments. Multi-worker deployments
    # must use a shared limiter at the gateway or a shared backing store.
    app.state.auth_rate_limiter = SlidingWindowRateLimiter()
    from app.services.reports import ReportsService
    app.state.report_service = ReportsService(repos) if repos else None
    # Automation rules live for the server's lifetime (same as a desktop
    # session); the engine is created once, not per request.
    from app.services.automation import AutomationEngine
    app.state.automation = AutomationEngine(
        repos, log_sink=lambda msg: None) if repos else None

    app.add_exception_handler(MedFlowError, error_handler)

    def _limit_auth(request: Request, scope: str, limit: int, window_seconds: int = 60,
                    identity: str | None = None) -> None:
        client_host = request.client.host if request.client else "unknown"
        keys = [f"{scope}:ip:{client_host}"]
        if identity:
            keys.append(f"{scope}:identity:{identity}")
        retry_after = None
        for key in keys:
            wait = request.app.state.auth_rate_limiter.consume(
                key, limit=limit, window_seconds=window_seconds
            )
            if wait is not None:
                retry_after = max(retry_after or 0, wait)
        if retry_after is not None:
            raise HTTPException(
                status_code=429,
                detail="Too many attempts. Please wait before trying again.",
                headers={"Retry-After": str(retry_after)},
            )

    def _require_same_origin(request: Request) -> None:
        """Require a same-origin Origin on browser authentication submissions."""
        from urllib.parse import urlsplit
        origin = request.headers.get("Origin")
        if not origin:
            raise HTTPException(status_code=403, detail="Missing Origin header")
        parsed = urlsplit(origin)
        if parsed.scheme != request.url.scheme or parsed.netloc != request.url.netloc:
            raise HTTPException(status_code=403, detail="Cross-origin request rejected")

    def _issue_registered_token(request: Request, payload: dict, ttl: int,
                                client_type: str = "api", device_id: str | None = None) -> str:
        token = issue(payload, request.app.state.token_secret, ttl=ttl)
        claims = verify(token, request.app.state.token_secret)
        SessionRegistry(request.app.state.repos["users"].db).register(
            claims["jti"], int(claims["sub"]), int(claims["exp"]),
            client_type, device_id=device_id,
        )
        return token

    def _auth_response(request: Request, token: str, ttl: int, user_data: dict,
                       remember: bool = False):
        if is_web_session_request(request):
            _require_same_origin(request)
            response = JSONResponse({
                "session": {"remember": remember, "expires_in": ttl},
                "user": user_data,
            })
            set_browser_session(response, request, token, ttl)
            return response
        return {"token": token, "user": user_data}

    # --------------------------------------------------------------- auth

    @app.post("/api/auth/login", tags=["auth"])
    def login(body: LoginRequest, request: Request):
        if is_web_session_request(request):
            _require_same_origin(request)
        _limit_auth(request, "login", limit=5, identity=body.username.strip().casefold())
        users = request.app.state.repos["users"]
        from app.services.security import SecurityService
        security = SecurityService(users)
        try:
            user = security.authenticate(body.username, body.password)
        except MedFlowError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        secret = request.app.state.token_secret
        policy = sessions_policy.policy_from(
            request.app.state.config.session if request.app.state.config else None)
        ttl = sessions_policy.ttl_for(policy, body.remember)
        token = _issue_registered_token(request, {
            "sub": user.user_id,
            "username": user.username,
            "role": user.role,
            "display_name": user.display_name,
            "remember": body.remember,
        }, ttl, "browser" if is_web_session_request(request) else "api")
        return _auth_response(request, token, ttl, {
            "id": user.user_id, "username": user.username,
            "display_name": user.display_name, "role": user.role,
            "permissions": sorted(security.permissions(user)),
            "temporary": user.role == "temporary",
            "expires_at": user.expires_at,
        }, remember=body.remember)

    @app.post("/api/auth/signup", status_code=201, tags=["auth"])
    def signup(body: SignupRequest, request: Request = None):
        """Open self-service registration.

        The first account ever created becomes the administrator; everyone
        after that signs up as a viewer pending staff promotion. Temporarily
        closable via config for private deployments.
        """
        if is_web_session_request(request):
            _require_same_origin(request)
        _limit_auth(request, "signup", limit=5)
        cfg = request.app.state.config
        from app.services.onboarding import PENDING_ROLE
        if body.invite_code:
            # Invited signups bypass the open-signup toggle but land pending.
            from app.services.onboarding import OnboardingService
            ob = OnboardingService(request.app.state.repos, actor="signup")
            try:
                user = ob.signup_with_invite(
                    body.invite_code, body.username, body.display_name,
                    body.password, body.email)
            except MedFlowError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            return {"pending": True, "user": {
                "id": user.user_id, "username": user.username,
                "display_name": user.display_name, "role": user.role,
                "message": "Account created — an administrator still "
                           "needs to approve it before you can sign in."}}
        if cfg and not getattr(cfg, "allow_open_signup", True):
            raise HTTPException(status_code=403, detail="Signup is disabled here")
        from app.services.security import SecurityService
        security = SecurityService(request.app.state.repos["users"])
        try:
            user = security.signup(body.username, body.display_name,
                                   body.password, body.email)
        except MedFlowError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        secret = request.app.state.token_secret
        policy = sessions_policy.policy_from(
            request.app.state.config.session if request.app.state.config else None)
        token = _issue_registered_token(request, {
            "sub": user.user_id, "username": user.username, "role": user.role,
        }, policy.normal_ttl, "browser" if is_web_session_request(request) else "api")
        return _auth_response(request, token, policy.normal_ttl, {
            "id": user.user_id, "username": user.username,
            "display_name": user.display_name, "role": user.role,
            "permissions": sorted(security.permissions(user)),
            "temporary": user.role == "temporary",
            "expires_at": user.expires_at,
        }, remember=False)

    @app.get("/api/auth/config", tags=["auth"])
    def auth_config(request: Request = None):
        """Public: what the login/signup pages should render."""
        cfg = request.app.state.config
        return {
            "google_enabled": request.app.state.google_client_id is not None,
            "open_signup": bool(getattr(cfg, "allow_open_signup", True)) if cfg else True,
        }

    @app.post("/api/auth/google", tags=["auth"])
    def google_login(body: GoogleLoginRequest, request: Request = None):
        """Verify a Google ID token and sign in (or provision) the user."""
        if is_web_session_request(request):
            _require_same_origin(request)
        _limit_auth(request, "google-login", limit=5)
        if not request.app.state.google_client_id:
            raise HTTPException(status_code=501, detail="Google sign-in not configured")
        from app.server.google import verify_google_token
        info = verify_google_token(body.id_token, request.app.state.google_client_id)
        from app.services.security import SecurityService
        security = SecurityService(request.app.state.repos["users"])
        try:
            user = security.authenticate_google(
                info["sub"], info["email"], info.get("name") or "")
        except MedFlowError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        secret = request.app.state.token_secret
        policy = sessions_policy.policy_from(
            request.app.state.config.session if request.app.state.config else None)
        ttl = sessions_policy.ttl_for(policy, body.remember)
        token = _issue_registered_token(request, {
            "sub": user.user_id, "username": user.username,
            "role": user.role, "remember": body.remember,
        }, ttl, "browser" if is_web_session_request(request) else "api")
        return _auth_response(request, token, ttl, {
            "id": user.user_id, "username": user.username,
            "display_name": user.display_name, "role": user.role,
            "permissions": sorted(security.permissions(user)),
            "temporary": user.role == "temporary",
            "expires_at": user.expires_at,
        }, remember=body.remember)

    # ------------------------------------------------- desktop pairing

    @app.post("/api/pairing/code", status_code=201, tags=["auth"])
    def pairing_code(body: PairingStart, user=Depends(current_user),
                     request: Request = None):
        _limit_auth(request, "pairing-create", limit=5, identity=str(user["sub"]))
        """Create a one-time code so the desktop app can pair with this server.

        The signed-in user runs the desktop app, types this code there, and the
        workstation inherits the identity that created it — including a session
        established through Google on the web. Codes live 10 minutes and are
        consumed on first use.
        """
        repos = request.app.state.repos
        record = repos["users"].get(int(user["sub"]))
        email = (record.email if record else None) or \
            f"{user['username']}@paired.local"
        try:
            entry = pairing.issue_code(
                {
                    "sub": user["sub"],
                    "username": user["username"],
                    "email": email,
                    "display_name": user.get("display_name") or user["username"],
                    "role": user["role"],
                    "auth_provider": record.auth_provider if record else "password",
                },
                label=body.label,
            )
        except PairingError as exc:
            raise HTTPException(status_code=429, detail=str(exc))
        from app.models import AuditEvent
        repos["audit"].record(AuditEvent(
            action="pairing", entity_type="session", entity_id=user["username"],
            actor=user["username"], device_id="web"))
        return entry

    @app.post("/api/pairing/redeem", tags=["auth"])
    def pairing_redeem(body: PairingRedeem, request: Request = None):
        """Exchange a one-time pairing code for a session (desktop side)."""
        _limit_auth(request, "pairing-redeem", limit=5)
        device_id = body.device_id.strip()
        if not device_id or len(device_id) > 128:
            raise HTTPException(status_code=422, detail="device_id must be 1-128 characters")
        try:
            identity = pairing.redeem_code(body.code)
        except PairingError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        from app.services.security import SecurityService
        security = SecurityService(request.app.state.repos["users"])
        try:
            user = security.pair_workstation(identity)
        except MedFlowError as exc:
            raise HTTPException(status_code=401, detail=str(exc))
        secret = request.app.state.token_secret
        policy = sessions_policy.policy_from(
            request.app.state.config.session if request.app.state.config else None)
        db = request.app.state.repos["users"].db
        existing_device = db.execute(
            "SELECT owner_user_id, revoked_at FROM devices WHERE device_id = ?",
            (device_id,),
        ).fetchone()
        if existing_device and existing_device["revoked_at"] is not None:
            raise HTTPException(status_code=403, detail="This workstation was revoked; an administrator must reassign or reactivate it before pairing")
        if (existing_device and existing_device["owner_user_id"] is not None
                and int(existing_device["owner_user_id"]) != int(user.user_id)):
            raise HTTPException(status_code=403, detail="This workstation is assigned to another account")
        from app.utils.dates import to_iso, utcnow
        registry = SessionRegistry(db)
        registry.revoke_device(device_id)
        db.execute(
            """
            INSERT INTO devices
                (device_id, label, registered_at, owner_user_id, unit_id, revoked_at)
            VALUES (?, ?, ?, ?, ?, NULL)
            ON CONFLICT(device_id) DO UPDATE SET
                owner_user_id = excluded.owner_user_id,
                unit_id = COALESCE(devices.unit_id, excluded.unit_id),
                label = excluded.label
            """,
            (device_id, "Paired desktop workstation", to_iso(utcnow()),
             user.user_id, user.unit_id),
        )
        token = _issue_registered_token(request, {
            "sub": user.user_id, "username": user.username, "role": user.role,
            "device_id": device_id,
        }, policy.remember_ttl, "desktop", device_id=device_id)
        return {"token": token, "identity": identity, "user": {
            "id": user.user_id, "username": user.username,
            "display_name": user.display_name, "role": user.role,
            "permissions": sorted(security.permissions(user)),
        }}

    # ------------------------------------------------- temporary access

    @app.get("/api/temp-users", tags=["access"])
    def list_temp_users(user=Depends(current_user), request: Request = None):
        require(user, "users.manage")
        return [{
            "id": u.user_id, "username": u.username, "label": u.display_name,
            "expires_at": u.expires_at, "active": u.active,
            "patient_ids": u.scoped_patient_ids(),
            "expired": u.is_expired(
                __import__("app.utils.dates", fromlist=["to_iso"]).to_iso(
                    __import__("app.utils.dates", fromlist=["utcnow"]).utcnow())),
        } for u in request.app.state.repos["users"].list(active_only=False)
          if u.role == "temporary"]

    @app.post("/api/temp-users", status_code=201, tags=["access"])
    def create_temp_user(body: TempUserRequest, user=Depends(current_user),
                         request: Request = None):
        require(user, "users.manage")
        from app.services.security import SecurityService
        security = SecurityService(request.app.state.repos["users"])
        creator = request.app.state.repos["users"].get(user["sub"])
        try:
            guest, password = security.create_temporary_user(
                creator, body.label, body.hours, body.patient_ids)
        except MedFlowError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return {"username": guest.username, "password": password,
                "expires_at": guest.expires_at, "label": guest.display_name}

    @app.delete("/api/temp-users/{user_id}", tags=["access"])
    def revoke_temp_user(user_id: int, user=Depends(current_user),
                         request: Request = None):
        require(user, "users.manage")
        target = request.app.state.repos["users"].get(user_id)
        if not target or target.role != "temporary":
            raise HTTPException(status_code=404, detail="No such temporary user")
        target.active = False
        request.app.state.repos["users"].update(target, ["active"])
        SessionRegistry(request.app.state.repos["users"].db).revoke_user(user_id)
        return {"ok": True}

    @app.get("/api/auth/me", tags=["auth"])
    def me(user=Depends(current_user)):
        return {
            "id": user["sub"], "username": user["username"],
            "display_name": user["display_name"], "role": user["role"],
            "permissions": user["permissions"],
            "temporary": user["temporary"],
            "expires_at": user["expires_at"],
        }

    @app.post("/api/auth/logout", tags=["auth"])
    def logout(request: Request, user=Depends(current_user)):
        SessionRegistry(request.app.state.repos["users"].db).revoke(user["jti"])
        response = JSONResponse({"ok": True})
        clear_browser_session(response, request)
        return response

    @app.post("/api/auth/refresh", tags=["auth"])
    def refresh_session(request: Request = None, user=Depends(current_user)):
        """Roll the session's expiry forward while the user stays active.

        The web workspace calls this hourly; a clinic on a long shift is
        never logged out mid-visit. Remembered sessions always renew;
        ordinary ones follow the operator's sliding-refresh setting.
        """
        policy = sessions_policy.policy_from(
            request.app.state.config.session if request.app.state.config else None)
        remember = bool(user.get("remember"))
        record = request.app.state.repos["users"].get(int(user["sub"]))
        payload = {
            "sub": record.user_id if record else user["sub"],
            "username": user["username"],
            "role": user["role"],
            "remember": remember,
        }
        rolled = sessions_policy.refreshed_payload(payload, policy)
        ttl = sessions_policy.ttl_for(policy, remember)
        if not rolled:
            ttl = max(1, int(user.get("token_expires_at", 0)) - int(__import__("time").time()))
        registry = SessionRegistry(request.app.state.repos["users"].db)
        registry.revoke(user["jti"])
        token = _issue_registered_token(
            request, payload, ttl,
            "browser" if is_web_session_request(request) else "api",
        )
        if is_web_session_request(request) and request.cookies.get("medflow_session"):
            response = JSONResponse({"refreshed": bool(rolled), "expires_in": ttl})
            set_browser_session(response, request, token, ttl)
            return response
        return {"token": token, "refreshed": bool(rolled), "expires_in": ttl}

    @app.get("/api/settings/session", tags=["settings"])
    def get_session_policy(request: Request = None):
        """Public summary so the login page can explain its checkbox."""
        cfg = request.app.state.config
        s = cfg.session if cfg else SessionConfig()
        return {"token_ttl_hours": s.token_ttl_hours,
                "remember_me_days": s.remember_me_days,
                "sliding_refresh": bool(s.sliding_refresh),
                "logouts_enabled": bool(getattr(s, "logouts_enabled", True))}

    @app.patch("/api/settings/session", tags=["settings"])
    def set_session_policy(body: SessionPolicyIn, user=Depends(current_user),
                           request: Request = None):
        """Administrator sets how long sign-ins last. Applies to new logins."""
        require(user, "users.manage")
        cfg = request.app.state.config
        if cfg is None:
            raise HTTPException(status_code=503, detail="No runtime config")
        s = cfg.session
        if body.token_ttl_hours is not None:
            if not 1 <= body.token_ttl_hours <= 8760:
                raise HTTPException(status_code=400,
                                    detail="Session hours must be 1-8760")
            s.token_ttl_hours = int(body.token_ttl_hours)
        if body.remember_me_days is not None:
            if not 1 <= body.remember_me_days <= 7:
                raise HTTPException(status_code=400,
                                    detail="Remember-me is capped at 7 days (a week)")
            s.remember_me_days = int(body.remember_me_days)
        if body.sliding_refresh is not None:
            s.sliding_refresh = bool(body.sliding_refresh)
        if body.logouts_enabled is not None:
            s.logouts_enabled = bool(body.logouts_enabled)
        cfg.save()
        from app.models import AuditEvent
        request.app.state.repos["audit"].record(AuditEvent(
            action="updated", entity_type="session_policy",
            entity_id=user["username"],
            details=(f"Session policy: {s.token_ttl_hours}h sign-ins, "
                     f"{s.remember_me_days}d remember-me, "
                     f"rolling {'on' if s.sliding_refresh else 'off'}, "
                     f"sign-out {'on' if getattr(s, 'logouts_enabled', True) else 'pinned off'}"),
            actor=user["username"], device_id="server"))
        return {"token_ttl_hours": s.token_ttl_hours,
                "remember_me_days": s.remember_me_days,
                "sliding_refresh": bool(s.sliding_refresh),
                "logouts_enabled": bool(getattr(s, "logouts_enabled", True))}

    # ------------------------------------------------------------ patients

    @app.get("/api/patients", tags=["patients"])
    def search_patients(
        q: str = "",
        limit: int = 200,
        user=Depends(current_user),
        patients=Depends(get_patient_service),
    ):
        require(user, "patients.view")
        return [s.to_row() for s in patients.search(q, limit)]

    @app.get("/api/patients/by-diagnosis", tags=["patients"])
    def patients_by_diagnosis(q: str = "", limit: int = 200,
                              user=Depends(current_user),
                              patients=Depends(get_patient_service)):
        """Directory view: everyone whose active problem list matches."""
        require(user, "patients.view")
        return [r for r in patients.by_diagnosis(q, limit)]

    @app.get("/api/patients/by-department", tags=["patients"])
    def patients_by_department(department_id: int | None = None,
                               limit: int = 500,
                               user=Depends(current_user),
                               patients=Depends(get_patient_service)):
        """Roster view: one department's patients, or the whole facility."""
        require(user, "patients.view")
        return patients.by_department(department_id, limit)

    @app.get("/api/diagnoses", tags=["records"])
    def diagnoses_directory(q: str = "", limit: int = 200,
                            user=Depends(current_user),
                            records=Depends(get_records_service)):
        """Distinct conditions across the facility, with patient counts."""
        require(user, "records.view")
        return records.diagnoses_directory(q, limit)

    @app.post("/api/patients", status_code=201, tags=["patients"])
    def create_patient(
        body: PatientCreate,
        user=Depends(current_user),
        patients=Depends(get_patient_service),
    ):
        require(user, "patients.create")
        patient = patients.register(body.model_dump())
        return patient.to_row()

    @app.post("/api/patients/import", tags=["patients"])
    def import_patients(body: ImportRows, user=Depends(current_user),
                        patients=Depends(get_patient_service)):
        """Bring in a batch of records (spreadsheet paste / CSV rows)."""
        require(user, "patients.create")
        return patients.import_rows(body.rows, body.skip_invalid)

    @app.get("/api/patients/deleted", tags=["patients"])
    def deleted_patients(user=Depends(current_user),
                         request: Request = None):
        """Recycle bin: soft-deleted records, for restore (staff only)."""
        require(user, "settings.manage")
        patients = get_patient_service(request, user)
        return [s.to_row() for s in patients.deleted_patients()]

    @app.get("/api/patients/{patient_id}", tags=["patients"])
    def get_patient(
        patient_id: int,
        user=Depends(current_user),
        patients=Depends(get_patient_service),
    ):
        require(user, "patients.view")
        return patients.get(patient_id).to_row()

    @app.patch("/api/patients/{patient_id}", tags=["patients"])
    def update_patient(
        patient_id: int,
        body: PatientUpdate,
        user=Depends(current_user),
        patients=Depends(get_patient_service),
    ):
        require(user, "patients.edit")
        # exclude_unset keeps PATCH semantics: omitted = unchanged, null = clear.
        data = body.model_dump(exclude_unset=True)
        patient = patients.update(patient_id, data)
        return patient.to_row()

    @app.delete("/api/patients/{patient_id}", tags=["patients"])
    def delete_patient(
        patient_id: int,
        user=Depends(current_user),
        patients=Depends(get_patient_service),
    ):
        require(user, "patients.delete")
        if not patients.delete(patient_id):
            raise HTTPException(status_code=409, detail="Already deleted")
        return {"ok": True}

    @app.post("/api/patients/{patient_id}/restore", tags=["patients"])
    def restore_patient(
        patient_id: int,
        user=Depends(current_user),
        patients=Depends(get_patient_service),
    ):
        require(user, "patients.delete")
        return {"ok": patients.restore(patient_id)}

    # -------------------------------------------------- versions & progression

    @app.get("/api/patients/{patient_id}/versions", tags=["patients"])
    def patient_versions(
        patient_id: int,
        field: str | None = None,
        user=Depends(current_user),
        patients=Depends(get_patient_service),
    ):
        """The record's story: who updated it, what changed, and when."""
        require(user, "patients.view")
        if field:
            return patients.field_changes(patient_id, field)
        return patients.versions(patient_id)

    @app.get("/api/patients/{patient_id}/chart", tags=["patients"])
    def patient_chart(
        patient_id: int,
        user=Depends(current_user),
        patients=Depends(get_patient_service),
    ):
        require(user, "patients.view")
        chart = patients.chart(patient_id)
        p = chart.pop("patient")
        return {
            "patient": p.to_row(),
            **{k: [i.to_row() if hasattr(i, "to_row") else i
                   for i in v] for k, v in chart.items()},
        }

    # ---------------------------------------------- record template (custom fields)

    @app.get("/api/template/fields", tags=["records"])
    def template_fields(all: bool = False,
                        user=Depends(current_user),
                        templates=Depends(get_template_service)):
        """The facility's chart fields. Staff edit; everyone can read."""
        require(user, "records.view")
        return [f.to_row() for f in templates.fields(include_inactive=all)]

    @app.post("/api/template/fields", status_code=201, tags=["records"])
    def template_create_field(body: dict, user=Depends(current_user),
                              templates=Depends(get_template_service)):
        """Add a chart field every patient record will carry."""
        require(user, "settings.manage")
        field = templates.create_field(body)
        return field.to_row()

    @app.patch("/api/template/fields/{template_id}", tags=["records"])
    def template_update_field(template_id: int, body: dict,
                              user=Depends(current_user),
                              templates=Depends(get_template_service)):
        """Rename, retype, regroup or reorder a chart field."""
        require(user, "settings.manage")
        return templates.update_field(template_id, body).to_row()

    @app.delete("/api/template/fields/{template_id}", tags=["records"])
    def template_archive_field(template_id: int, user=Depends(current_user),
                               templates=Depends(get_template_service)):
        """Take a field off the chart; saved values are kept, never lost."""
        require(user, "settings.manage")
        return templates.archive_field(template_id)

    @app.get("/api/patients/{patient_id}/template", tags=["records"])
    def patient_template_entries(
            patient_id: int, user=Depends(current_user),
            templates=Depends(get_template_service)):
        require(user, "patients.view")
        return templates.entries_by_section(patient_id)

    @app.put("/api/patients/{patient_id}/template", tags=["records"])
    def patient_template_set(
            patient_id: int, body: dict, user=Depends(current_user),
            templates=Depends(get_template_service)):
        """Fill in chart fields: {"values": {"<template_id>": "text"}}."""
        require(user, "records.edit")
        raw = body.get("values") or {}
        values: dict[int, str | None] = {}
        for key, text in raw.items():
            try:
                values[int(key)] = None if text is None else str(text)
            except (TypeError, ValueError):
                raise ValidationError({
                    "values": [f"'{key}' is not a field id — "
                               "use the number shown in the chart."]})
        entries = templates.set_patient_values(patient_id, values)
        return [e.to_row() for e in entries]

    # -------------------------------------------------- departments per patient

    @app.get("/api/patients/{patient_id}/departments", tags=["org"])
    def patient_departments(patient_id: int, user=Depends(current_user),
                            patients=Depends(get_patient_service)):
        """Every department this patient belongs to."""
        require(user, "patients.view")
        repos = patients.repos
        out = []
        for uid in patients.departments_of(patient_id):
            unit = repos["units"].get(uid)
            if unit:
                out.append({"unit_id": unit.unit_id, "name": unit.name})
        return out

    @app.put("/api/patients/{patient_id}/departments", tags=["org"])
    def patient_departments_set(patient_id: int, body: dict,
                                user=Depends(current_user),
                                patients=Depends(get_patient_service)):
        """Replace memberships: {"unit_ids": [1, 3]} (empty list clears)."""
        require(user, "patients.edit")
        ids = patients.set_departments(patient_id, body.get("unit_ids") or [])
        return {"unit_ids": ids}

    # -------------------------------------------------- notifications

    @app.get("/api/notifications", tags=["notifications"])
    def notifications(limit: int = 50, user=Depends(current_user),
                      request: Request = None):
        from app.services.onboarding import NotificationService
        ns = NotificationService(request.app.state.repos)
        return {
            "unread": ns.unread_count(user["sub"]),
            "items": ns.feed(user["sub"], limit),
        }

    @app.post("/api/notifications/{notification_id}/read", tags=["notifications"])
    def notification_read(notification_id: int, body: dict,
                          user=Depends(current_user), request: Request = None):
        """Mark read or unread: {"read": true|false}."""
        from app.services.onboarding import NotificationService
        ns = NotificationService(request.app.state.repos)
        row = ns.mark(user["sub"], notification_id, bool(body.get("read", True)))
        if not row:
            raise HTTPException(status_code=404, detail="No such notification")
        return row

    @app.post("/api/notifications/read-all", tags=["notifications"])
    def notifications_read_all(user=Depends(current_user),
                               request: Request = None):
        from app.services.onboarding import NotificationService
        ns = NotificationService(request.app.state.repos)
        return {"marked": ns.mark_all(user["sub"])}

    # -------------------------------------------------- onboarding: invites & approval

    @app.get("/api/invites", tags=["org"])
    def list_invites(user=Depends(current_user),
                     ob=Depends(get_onboarding_service)):
        require(user, "users.manage")
        return ob.list_invites()

    @app.post("/api/invites", status_code=201, tags=["org"])
    def create_invite(body: dict, user=Depends(current_user),
                      ob=Depends(get_onboarding_service)):
        """Mint an invite code for a new hire."""
        require(user, "users.manage")
        return ob.create_invite(
            role=body.get("role") or "viewer",
            unit_id=int(body["unit_id"]) if body.get("unit_id") else None,
            label=body.get("label"),
            days_valid=int(body.get("days_valid") or 14),
            max_uses=int(body.get("max_uses") or 1))

    @app.post("/api/invites/validate", tags=["org"])
    def validate_invite(body: dict):
        """Public: does this code work? (signup page pre-check; no use spent)"""
        from app.services.onboarding import OnboardingService
        repos = app.state.repos
        ob = OnboardingService(repos, actor="signup")
        invite = ob.peek(body.get("code") or "")
        if not invite:
            raise ValidationError({"code": [
                "This invite code is not valid (expired, used up, or "
                "withdrawn). Ask your administrator for a new one."]})
        return {"valid": True, "role": invite["role"],
                "label": invite.get("label")}

    @app.post("/api/invites/{invite_id}/revoke", tags=["org"])
    def revoke_invite(invite_id: int, user=Depends(current_user),
                      ob=Depends(get_onboarding_service)):
        require(user, "users.manage")
        ob.revoke_invite(invite_id)
        return {"revoked": invite_id}

    @app.get("/api/onboarding/pending", tags=["org"])
    def pending_accounts(user=Depends(current_user),
                         ob=Depends(get_onboarding_service)):
        require(user, "users.manage")
        return [u.to_row() for u in ob.pending_accounts()]

    @app.post("/api/onboarding/{user_id}/approve", tags=["org"])
    def approve_account(user_id: int, body: dict = None,
                        user=Depends(current_user),
                        ob=Depends(get_onboarding_service)):
        """Approve a pending account — audit-stamped who approved whom."""
        require(user, "users.manage")
        u = ob.approve(user_id, (body or {}).get("note") or "")
        return u.to_row()

    @app.post("/api/onboarding/{user_id}/decline", tags=["org"])
    def decline_account(user_id: int, body: dict = None,
                        user=Depends(current_user),
                        ob=Depends(get_onboarding_service)):
        require(user, "users.manage")
        u = ob.decline(user_id, (body or {}).get("note") or "")
        return u.to_row()

    # -------------------------------------------------- clinical records

    @app.post("/api/patients/{patient_id}/vitals", status_code=201, tags=["records"])
    def add_vitals(patient_id: int, body: VitalsCreate, user=Depends(current_user),
                   records=Depends(get_records_service)):
        require(user, "records.edit")
        v = records.add_vitals(patient_id, body.model_dump())
        return v.to_row()

    @app.post("/api/patients/{patient_id}/diagnoses", status_code=201, tags=["records"])
    def add_diagnosis(patient_id: int, body: DiagnosisCreate,
                      user=Depends(current_user), records=Depends(get_records_service)):
        require(user, "records.edit")
        return records.add_diagnosis(
            patient_id, body.description, body.code, body.status
        ).to_row()

    @app.post("/api/patients/{patient_id}/medications", status_code=201, tags=["records"])
    def add_medication(patient_id: int, body: MedicationCreate,
                       user=Depends(current_user), records=Depends(get_records_service)):
        require(user, "records.edit")
        return records.add_medication(
            patient_id, body.name, body.dose, body.route, body.frequency
        ).to_row()

    @app.post("/api/patients/{patient_id}/medications/{medication_id}/discontinue",
              tags=["records"])
    def discontinue_medication(medication_id: int, user=Depends(current_user),
                               records=Depends(get_records_service)):
        require(user, "records.edit")
        return records.discontinue_medication(medication_id).to_row()

    @app.post("/api/patients/{patient_id}/allergies", status_code=201, tags=["records"])
    def add_allergy(patient_id: int, body: AllergyCreate,
                    user=Depends(current_user), records=Depends(get_records_service)):
        require(user, "records.edit")
        return records.add_allergy(
            patient_id, body.substance, body.reaction, body.severity
        ).to_row()

    @app.post("/api/patients/{patient_id}/lab-results", status_code=201, tags=["records"])
    def add_lab_result(patient_id: int, body: LabResultCreate,
                       user=Depends(current_user), records=Depends(get_records_service)):
        require(user, "records.edit")
        return records.add_lab_result(
            patient_id, body.panel, body.analyte, body.value, body.unit,
            body.reference_range, body.flag,
        ).to_row()

    @app.post("/api/patients/{patient_id}/notes", status_code=201, tags=["records"])
    def add_note(patient_id: int, body: NoteCreate, user=Depends(current_user),
                 records=Depends(get_records_service)):
        require(user, "records.edit")
        return records.add_note(patient_id, body.body, body.category).to_row()

    # ------------------------------------------------------- encounters
    @app.post("/api/patients/{patient_id}/encounters", status_code=201, tags=["records"])
    def create_encounter(patient_id: int, body: dict, user=Depends(current_user),
                         records=Depends(get_records_service)):
        require(user, "records.edit")
        enc = records.create_encounter(
            patient_id,
            provider=body.get("provider") or user["username"],
            encounter_type=body.get("encounter_type") or "outpatient",
            appointment_id=body.get("appointment_id"),
            unit_id=body.get("unit_id") or user.get("unit_id"),
        )
        return enc.to_row()

    @app.get("/api/patients/{patient_id}/encounters", tags=["records"])
    def list_encounters(patient_id: int, user=Depends(current_user),
                        records=Depends(get_records_service)):
        require(user, "records.view")
        return [e.to_row() for e in records.list_encounters(patient_id)]

    @app.post("/api/encounters/{encounter_uuid}/complete", tags=["records"])
    def complete_encounter(encounter_uuid: str, user=Depends(current_user),
                           records=Depends(get_records_service)):
        require(user, "records.edit")
        enc = records.complete_encounter(encounter_uuid)
        return enc.to_row()

    # ------------------------------------------------------- appointments

    @app.get("/api/appointments", tags=["appointments"])
    def list_appointments(scope: str = "upcoming", provider: str | None = None,
                          user=Depends(current_user),
                          records=Depends(get_records_service)):
        """The front desk list; add ?provider=Name for one clinician's book."""
        require(user, "appointments.view")
        if scope == "today":
            return records.todays_schedule(provider=provider)
        return records.upcoming_appointments(provider=provider)

    @app.get("/api/appointments/providers", tags=["appointments"])
    def list_providers(user=Depends(current_user),
                       records=Depends(get_records_service)):
        """Clinicians with appointments on the books — for filter menus."""
        require(user, "appointments.view")
        return records.providers()

    @app.post("/api/appointments", status_code=201, tags=["appointments"])
    def schedule_appointment(body: AppointmentCreate, patient_id: int,
                             user=Depends(current_user),
                             records=Depends(get_records_service)):
        require(user, "appointments.manage")
        return records.schedule_appointment(
            patient_id, body.scheduled_at, body.provider, body.reason,
            body.duration_minutes,
        )

    @app.patch("/api/appointments/{appointment_id}/status", tags=["appointments"])
    def set_appointment_status(appointment_id: int, body: AppointmentStatus,
                               user=Depends(current_user),
                               records=Depends(get_records_service)):
        require(user, "appointments.manage")
        return records.set_appointment_status(appointment_id, body.status)

    # ---------------------------------------------------------------- org

    @app.get("/api/org/units", tags=["org"])
    def list_units(user=Depends(current_user), request: Request = None):
        require(user, "settings.manage")
        repos = request.app.state.repos
        return [u.to_row() for u in repos["units"].list()]

    @app.post("/api/org/units", status_code=201, tags=["org"])
    def create_unit(body: UnitCreate, user=Depends(current_user),
                    request: Request = None):
        require(user, "settings.manage")
        repos = request.app.state.repos
        from app.services.org import OrgService
        from app.services.security import SecurityService
        svc = OrgService(repos, SecurityService(repos["users"]))
        return svc.create_unit(body.name, body.kind, body.parent_id).to_row()

    @app.get("/api/org/devices", tags=["org"])
    def list_workstations(user=Depends(current_user), request: Request = None):
        require(user, "settings.manage")
        rows = request.app.state.repos["users"].db.execute(
            "SELECT device_id, label, unit_id, owner_user_id, registered_at, last_seen_at, revoked_at, scope_version FROM devices ORDER BY registered_at DESC"
        ).fetchall()
        return [dict(row) for row in rows]

    @app.patch("/api/org/devices/{device_id}/scope", tags=["org"])
    def assign_workstation_scope(device_id: str, body: dict, user=Depends(current_user), request: Request = None):
        require(user, "settings.manage")
        unit_id = body.get("unit_id")
        if not isinstance(unit_id, int):
            raise HTTPException(status_code=422, detail="unit_id must be an integer")
        repos = request.app.state.repos
        if not repos["units"].get(unit_id):
            raise HTTPException(status_code=404, detail="Unit not found")
        db = repos["users"].db
        row = db.execute("SELECT device_id FROM devices WHERE device_id = ?", (device_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Workstation not found")
        db.execute("UPDATE devices SET unit_id = ?, scope_version = scope_version + 1, revoked_at = NULL WHERE device_id = ?", (unit_id, device_id))
        SessionRegistry(db).revoke_device(device_id)
        repos["audit"].record(__import__("app.models", fromlist=["AuditEvent"]).AuditEvent(
            action="updated", entity_type="device", entity_id=device_id,
            details=f"Workstation scope changed to unit {unit_id}; re-pairing required",
            actor=user["username"], device_id="server"))
        result = db.execute("SELECT device_id, label, unit_id, owner_user_id, registered_at, last_seen_at, revoked_at, scope_version FROM devices WHERE device_id = ?", (device_id,)).fetchone()
        return dict(result)

    @app.post("/api/org/devices/{device_id}/revoke", tags=["org"])
    def revoke_workstation(device_id: str, user=Depends(current_user), request: Request = None):
        require(user, "settings.manage")
        db = request.app.state.repos["users"].db
        row = db.execute("SELECT device_id FROM devices WHERE device_id = ?", (device_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Workstation not found")
        from app.utils.dates import to_iso, utcnow
        revoked_at = to_iso(utcnow())
        db.execute("UPDATE devices SET revoked_at = ? WHERE device_id = ?", (revoked_at, device_id))
        count = SessionRegistry(db).revoke_device(device_id)
        request.app.state.repos["audit"].record(__import__("app.models", fromlist=["AuditEvent"]).AuditEvent(
            action="revoked", entity_type="device", entity_id=device_id,
            details=f"Workstation revoked; {count} session(s) invalidated",
            actor=user["username"], device_id="server"))
        return {"device_id": device_id, "revoked": True, "revoked_sessions": count}

    @app.get("/api/departments", tags=["org"])
    def list_departments(user=Depends(current_user), request: Request = None):
        """Departments for dropdowns and lists — needs only patient visibility.

        Returns id/name plus a live count of patients filed under each, so
        managers can see the shape of their facility at a glance.
        """
        require(user, "patients.view")
        repos = request.app.state.repos
        counts = repos["units"].patient_counts()
        return [
            {"id": u.unit_id, "name": u.name, "kind": u.kind,
             "patient_count": counts.get(u.unit_id, 0)}
            for u in repos["units"].list()
        ]

    @app.patch("/api/org/units/{unit_id}", tags=["org"])
    def rename_unit(unit_id: int, body: UnitRename,
                    user=Depends(current_user), request: Request = None):
        require(user, "settings.manage")
        repos = request.app.state.repos
        from app.services.org import OrgService
        from app.services.security import SecurityService
        svc = OrgService(repos, SecurityService(repos["users"]))
        try:
            return svc.rename_unit(unit_id, body.name).to_row()
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        # ValidationError bubbles to the global handler (422 + field errors).

    @app.delete("/api/org/units/{unit_id}", tags=["org"])
    def delete_unit(unit_id: int, user=Depends(current_user),
                    request: Request = None):
        require(user, "settings.manage")
        repos = request.app.state.repos
        from app.services.org import OrgService
        from app.services.security import SecurityService
        svc = OrgService(repos, SecurityService(repos["users"]))
        try:
            svc.delete_unit(unit_id)
        except NotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        # ValidationError bubbles to the global handler (422 + field errors).
        return {"deleted": unit_id}

    @app.get("/api/org/users", tags=["org"])
    def list_users(user=Depends(current_user), request: Request = None):
        require(user, "users.manage")
        repos = request.app.state.repos
        return [u.to_row() for u in repos["users"].list(active_only=False)]

    @app.post("/api/org/users", status_code=201, tags=["org"])
    def create_user(body: UserCreate, user=Depends(current_user),
                    request: Request = None):
        require(user, "users.manage")
        repos = request.app.state.repos
        from app.services.org import OrgService
        from app.services.security import SecurityService
        svc = OrgService(repos, SecurityService(repos["users"]))
        return svc.create_user(
            body.username, body.display_name, body.password, body.role,
            body.unit_id, body.job_title, body.phone,
        ).to_row()

    @app.patch("/api/org/users/{user_id}", tags=["org"])
    def patch_user(user_id: int, body: UserPatch, user=Depends(current_user),
                   request: Request = None):
        require(user, "users.manage")
        repos = request.app.state.repos
        from app.services.org import OrgService
        from app.services.security import SecurityService
        from app.models import AuditEvent
        actor = user["username"]
        svc = OrgService(repos, SecurityService(repos["users"]))
        if body.password:
            svc.change_password(user_id, body.password)
            SessionRegistry(repos["users"].db).revoke_user(user_id)
        if body.active is False:
            SessionRegistry(repos["users"].db).revoke_user(user_id)
        if body.role:
            svc.change_role(user_id, body.role)
        if body.active is not None:
            svc.set_user_active(user_id, body.active)
        profile = {k: getattr(body, k) for k in
                   ("display_name", "job_title", "phone", "unit_id")
                   if getattr(body, k) is not None}
        if profile:
            user = repos["users"].get(user_id)
            if not user:
                raise HTTPException(status_code=404, detail="No such user")
            for key, value in profile.items():
                setattr(user, key, value)
            repos["users"].update(user, list(profile))
            repos["audit"].record(AuditEvent(
                action="updated", entity_type="user",
                entity_id=str(user_id),
                details=f"Profile: {', '.join(profile)}",
                actor=actor, device_id="server"))
        return repos["users"].get(user_id).to_row()

    # ------------------------------------------------------------ backups

    def _automation_engine(request: Request):
        engine = request.app.state.automation
        if engine is None:
            raise HTTPException(status_code=503, detail="Automation unavailable")
        return engine

    def _backup_service(request: Request):
        """A BackupService bound to the same dirs the server was started with."""
        cfg = request.app.state.config
        data_dir = Path(cfg.data_dir) if cfg and cfg.data_dir else Path("data")
        base = data_dir.parent
        from app.services.backup import BackupService
        return BackupService(
            cfg.resolve_database_path(base) if cfg else "data/medflow.db",
            cfg.resolve_backup_dir(base) if cfg else "data/backups",
        )

    @app.get("/api/backups", tags=["settings"])
    def list_backups(user=Depends(current_user), request: Request = None):
        require(user, "settings.manage")
        return _backup_service(request).list_backups()

    @app.post("/api/backups", status_code=201, tags=["settings"])
    def create_backup(user=Depends(current_user), request: Request = None):
        require(user, "settings.manage")
        path = _backup_service(request).create_backup(label="manual")
        return {"created": path.name, "path": str(path)}

    @app.post("/api/backups/prune", tags=["settings"])
    def prune_backups(user=Depends(current_user), request: Request = None):
        require(user, "settings.manage")
        return {"removed": _backup_service(request).prune()}

    # ----------------------------------------------------- off-site backups

    def _offsite(request: Request):
        """Service + data dir for off-site operations."""
        cfg = request.app.state.config
        if cfg is None:
            raise HTTPException(status_code=503, detail="No runtime config")
        data_dir = Path(cfg.data_dir) if cfg.data_dir else Path("data")
        return OffsiteBackupService(cfg.cloud_backup, load_keys(data_dir)), cfg

    def _cloud_summary(request: Request) -> dict:
        cfg = request.app.state.config
        c = cfg.cloud_backup
        svc, _ = _offsite(request)
        remote = None
        if svc.configured():
            try:
                names = svc.list_remote()
                remote = {"objects": len(names)}
            except OffsiteError:
                remote = None
        return {
            "enabled": c.enabled,
            "provider": c.provider,
            "endpoint": c.endpoint,
            "bucket": c.bucket,
            "prefix": c.prefix,
            "region": c.region,
            "auto_upload": c.auto_upload,
            "keep_last_uploads": c.keep_last_uploads,
            "has_credentials": svc.credentials != ("", ""),
            "configured": svc.configured(),
            "remote": remote,
            "last_upload_at": c.last_upload_at,
            "last_upload_status": c.last_upload_status,
        }

    @app.get("/api/settings/cloud-backup", tags=["settings"])
    def get_cloud_backup(user=Depends(current_user), request: Request = None):
        require(user, "settings.manage")
        return _cloud_summary(request)

    @app.put("/api/settings/cloud-backup", tags=["settings"])
    def set_cloud_backup(body: CloudBackupIn, user=Depends(current_user),
                         request: Request = None):
        """Point MedFlow at the clinic's own bucket or WebDAV share.

        Credential fields are write-only: they are stored in
        ``offsite_keys.json`` (0600) and never echoed back.
        """
        require(user, "settings.manage")
        cfg = request.app.state.config
        c = cfg.cloud_backup
        changed = []
        if body.provider is not None:
            if body.provider not in ("none", "s3", "webdav"):
                raise HTTPException(status_code=400,
                                    detail="Provider must be none, s3 or webdav")
            c.provider = body.provider
            changed.append(f"provider={body.provider}")
        for field in ("endpoint", "bucket", "prefix", "region"):
            value = getattr(body, field)
            if value is not None:
                if field == "endpoint" and value.strip() and not \
                        value.startswith(("http://", "https://")):
                    raise HTTPException(
                        status_code=400,
                        detail="Endpoint must start with http:// or https://")
                setattr(c, field, value.strip() or None)
                changed.append(f"{field} set")
        if body.enabled is not None:
            c.enabled = body.enabled
            changed.append("enabled" if body.enabled else "disabled")
        if body.auto_upload is not None:
            c.auto_upload = body.auto_upload
            changed.append("auto_upload" if body.auto_upload else "manual upload")
        if body.keep_last_uploads is not None:
            if not 1 <= body.keep_last_uploads <= 365:
                raise HTTPException(status_code=400,
                                    detail="Keep 1-365 uploads")
            c.keep_last_uploads = int(body.keep_last_uploads)
            changed.append(f"keep last {c.keep_last_uploads}")

        if body.access_key_id or body.secret_access_key or body.username or body.password:
            data_dir = Path(cfg.data_dir) if cfg.data_dir else Path("data")
            keys = load_keys(data_dir)
            if body.access_key_id:
                keys["access_key_id"] = body.access_key_id.strip()
            if body.secret_access_key:
                keys["secret_access_key"] = body.secret_access_key.strip()
            if body.username:
                keys["username"] = body.username.strip()
            if body.password:
                keys["password"] = body.password
            save_keys(data_dir, keys)
            changed.append("credentials saved")

        cfg.save()
        from app.models import AuditEvent
        request.app.state.repos["audit"].record(AuditEvent(
            action="updated", entity_type="cloud_backup",
            entity_id=c.provider, details="; ".join(changed) or "no change",
            actor=user["username"], device_id="server"))
        return _cloud_summary(request)

    @app.post("/api/settings/cloud-backup/test", tags=["settings"])
    def test_cloud_backup(user=Depends(current_user), request: Request = None):
        """Check the storage is reachable and credentials work."""
        require(user, "settings.manage")
        svc, _ = _offsite(request)
        if not svc.configured():
            return {"ok": False,
                    "error": "Fill in provider, endpoint and credentials first."}
        try:
            objects = svc.list_remote()
            return {"ok": True, "objects": len(objects)}
        except OffsiteError as exc:
            return {"ok": False, "error": str(exc)}

    @app.post("/api/settings/cloud-backup/upload", tags=["settings"])
    def upload_cloud_backup(body: CloudPassphrase,
                            user=Depends(current_user), request: Request = None):
        """Create a local backup, encrypt it, and push it off-site.

        The passphrase never leaves this server unencrypted: it derives the
        AES key locally, and only the ciphertext travels. Losing it means
        losing the remote copies — it is never stored anywhere.
        """
        require(user, "settings.manage")
        if len(body.passphrase) < 8:
            raise HTTPException(status_code=400,
                                detail="Use a passphrase of at least 8 characters")
        svc, cfg = _offsite(request)
        if not svc.configured():
            raise HTTPException(status_code=400,
                                detail="Cloud backup is not fully configured")
        path = _backup_service(request).create_backup(label="offsite")
        try:
            result = svc.upload(path, body.passphrase)
        except OffsiteError as exc:
            cfg.cloud_backup.last_upload_status = f"failed: {exc}"
            cfg.save()
            raise HTTPException(status_code=502, detail=str(exc))
        cfg.cloud_backup.last_upload_at = result["uploaded"]
        cfg.cloud_backup.last_upload_status = "ok"
        cfg.save()
        try:
            pruned = svc.prune_remote()
        except OffsiteError:
            pruned = 0
        from app.models import AuditEvent
        request.app.state.repos["audit"].record(AuditEvent(
            action="created", entity_type="cloud_backup",
            entity_id=result["key"],
            details=f"Encrypted backup uploaded ({result['bytes']} bytes)",
            actor=user["username"], device_id="server"))
        return {**result, "pruned": pruned}

    # ---------------------------------------------------------- automation

    @app.get("/api/automation/rules", tags=["settings"])
    def list_rules(user=Depends(current_user), request: Request = None):
        require(user, "settings.manage")
        engine = _automation_engine(request)
        return [r.to_row() for r in engine.list_rules()]

    @app.post("/api/automation/rules", status_code=201, tags=["settings"])
    def create_rule(body: AutomationRuleIn, user=Depends(current_user),
                    request: Request = None):
        require(user, "settings.manage")
        engine = _automation_engine(request)
        try:
            rule = engine.add_rule(body.name, body.fact, body.operator,
                                   body.threshold, body.action)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        return rule.to_row()

    @app.delete("/api/automation/rules/{rule_id}", tags=["settings"])
    def delete_rule(rule_id: str, user=Depends(current_user),
                    request: Request = None):
        require(user, "settings.manage")
        engine = _automation_engine(request)
        if not engine.remove_rule(rule_id):
            raise HTTPException(status_code=404, detail="No such rule")
        return {"removed": rule_id}

    @app.post("/api/automation/run", tags=["settings"])
    def run_rules(user=Depends(current_user), request: Request = None):
        require(user, "settings.manage")
        return _automation_engine(request).run_once()

    # ------------------------------------------------------------ reports

    @app.get("/api/reports/dashboard", tags=["reports"])
    def dashboard(user=Depends(current_user), reports=Depends(get_reports_service)):
        require(user, "reports.view")
        return reports.dashboard()

    @app.get("/api/analytics", tags=["reports"])
    def analytics(user=Depends(current_user), request: Request = None,
                  reports=Depends(get_reports_service)):
        """One call for dashboards: trends, outcomes, workload, storage."""
        require(user, "reports.view")
        payload = reports.analytics()
        cfg = request.app.state.config
        if cfg and cfg.cloud_backup and cfg.cloud_backup.last_upload_at:
            payload["cloud_backup"] = {
                "enabled": cfg.cloud_backup.enabled,
                "provider": cfg.cloud_backup.provider,
                "last_upload_at": cfg.cloud_backup.last_upload_at,
                "last_upload_status": cfg.cloud_backup.last_upload_status,
            }
        return payload

    @app.get("/api/reports/{name}", tags=["reports"])
    def report(name: str, user=Depends(current_user),
               reports=Depends(get_reports_service)):
        require(user, "reports.view")
        return reports.dataset(name)

    @app.get("/api/export/{name}.csv", tags=["export"])
    def export_csv(name: str, user=Depends(current_user), request: Request = None):
        require(user, "export.data")
        from app.services.export import ExportService
        exporter = ExportService(request.app.state.report_service)
        return PlainTextResponse(
            exporter.dataset_csv(name),
            media_type="text/csv",
            headers={"Content-Disposition":
                     f'attachment; filename="medflow_{name}.csv"'},
        )

    @app.get("/api/export/{name}.json", tags=["export"])
    def export_json(name: str, user=Depends(current_user), request: Request = None):
        require(user, "export.data")
        from app.services.export import ExportService
        exporter = ExportService(request.app.state.report_service)
        return PlainTextResponse(
            exporter.dataset_json(name),
            media_type="application/json",
            headers={"Content-Disposition":
                     f'attachment; filename="medflow_{name}.json"'},
        )

    @app.get("/api/patients/{patient_id}/chart.html", tags=["export"])
    def patient_chart_html(patient_id: int, user=Depends(current_user),
                           patients=Depends(get_patient_service),
                           request: Request = None):
        require(user, "export.data")
        from app.services.export import ExportService
        chart = patients.chart(patient_id)
        exporter = ExportService(request.app.state.report_service)
        return HTMLResponse(exporter.patient_chart_html(chart))

    # --------------------------------------------------------------- sync

    def _require_bound_sync_device(user: dict, supplied_device_id: str | None) -> str:
        bound = user.get("device_id")
        if user.get("client_type") != "desktop" or not bound:
            raise HTTPException(
                status_code=403,
                detail={"code": "DEVICE_NOT_BOUND", "message": "A paired desktop session is required for synchronization"}
            )
        if supplied_device_id and supplied_device_id != bound:
            raise HTTPException(
                status_code=403,
                detail={"code": "DEVICE_ID_MISMATCH", "message": "device_id does not match the authenticated workstation"}
            )
        return bound

    @app.post("/api/sync/push", tags=["sync"])
    def sync_push(body: SyncPush, user=Depends(current_user),
                  request: Request = None):
        require(user, "sync.manage")
        device_id = _require_bound_sync_device(user, body.device_id)
        batch_id = (body.batch_id or body.change_id or "").strip()
        if not batch_id or len(batch_id) > 128:
            raise HTTPException(status_code=422, detail="A batch_id (or change_id) of 1-128 characters is required")
        repos = request.app.state.repos
        db = repos["patients"].db
        device = db.execute(
            "SELECT unit_id, scope_version FROM devices WHERE device_id = ? AND revoked_at IS NULL",
            (device_id,),
        ).fetchone()
        if not device:
            raise HTTPException(
                status_code=403,
                detail={"code": "DEVICE_REVOKED", "message": "This workstation has been revoked by an administrator"}
            )
        if device["unit_id"] is None:
            raise HTTPException(
                status_code=403,
                detail={"code": "DEPARTMENT_REQUIRED", "message": "Workstation must be assigned to a department before syncing"}
            )
        allowed_units = db.execute(
            "WITH RECURSIVE allowed(unit_id) AS (SELECT unit_id FROM units WHERE unit_id = ? UNION ALL SELECT u.unit_id FROM units u JOIN allowed a ON u.parent_id = a.unit_id) SELECT unit_id FROM allowed",
            (device["unit_id"],),
        ).fetchall()
        allowed_unit_ids = {int(row["unit_id"]) for row in allowed_units}
        for patient_row in body.patients:
            origin = patient_row.get("origin_unit_id")
            if origin is None:
                patient_row["origin_unit_id"] = int(device["unit_id"])
            elif int(origin) not in allowed_unit_ids:
                raise HTTPException(status_code=403, detail="Batch contains a patient outside the workstation's assigned unit scope")
        import json
        import hashlib
        from app.services.sync import SyncEngine
        payload_hash = hashlib.sha256(json.dumps(
            body.patients, sort_keys=True, separators=(",", ":"), default=str
        ).encode("utf-8")).hexdigest()
        # Batch receipt and all patient/conflict effects commit together.
        with db.transaction(immediate=True):
            prior = db.execute(
                "SELECT user_id, response_json, payload_hash FROM sync_batches WHERE device_id = ? AND batch_id = ?",
                (device_id, batch_id),
            ).fetchone()
            if prior:
                if int(prior["user_id"]) != int(user["sub"]):
                    raise HTTPException(status_code=409, detail="Batch identifier already belongs to another user")
                if prior["payload_hash"] and prior["payload_hash"] != payload_hash:
                    raise HTTPException(status_code=409, detail="Batch identifier was reused with a different payload")
                return json.loads(prior["response_json"])
            # Server receives batch via pull payload without binding local sync_state table
            server_repos = {k: v for k, v in repos.items() if k != "sync_state"}
            engine = SyncEngine(server_repos, device_id=device_id)
            report = engine.apply_pull_payload({"patients": body.patients})
            conflicted = sorted({c.patient_number for c in report.conflicts})
            submitted = [str(row.get("patient_number", "")) for row in body.patients]
            accepted_ids = sorted(set(submitted) - set(conflicted))
            cursor_row = repos["patients"]._query_one(
                "SELECT COALESCE(MAX(seq), 0) AS seq FROM sync_change_log"
            )
            response = {
                "accepted": len(accepted_ids),
                "accepted_patient_numbers": accepted_ids,
                "conflicted_patient_numbers": conflicted,
                "batch_id": batch_id,
                "server_cursor": int(cursor_row["seq"]),
                "report": {
                    "pushed": report.pushed, "pulled": report.pulled,
                    "conflicts": [c.describe() for c in report.conflicts],
                },
            }
            db.execute(
                "INSERT INTO sync_batches(device_id, batch_id, user_id, response_json, payload_hash, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (device_id, batch_id, int(user["sub"]), json.dumps(response, sort_keys=True),
                 payload_hash,
                 __import__("app.utils.dates", fromlist=["to_iso", "utcnow"]).to_iso(
                     __import__("app.utils.dates", fromlist=["utcnow"]).utcnow())),
            )
            return response

    @app.get("/api/sync/conflicts", tags=["sync"])
    def list_sync_conflicts(limit: int = 100, user=Depends(current_user),
                            request: Request = None):
        require(user, "sync.manage")
        require(user, "patients.view")
        return request.app.state.repos["sync_conflicts"].list_pending(limit)

    @app.get("/api/sync/conflicts/{conflict_id}", tags=["sync"])
    def get_sync_conflict(conflict_id: int, user=Depends(current_user),
                          request: Request = None):
        require(user, "sync.manage")
        require(user, "patients.view")
        conflict = request.app.state.repos["sync_conflicts"].get_conflict(conflict_id)
        if not conflict:
            raise HTTPException(status_code=404, detail="Conflict not found")
        return conflict

    @app.post("/api/sync/conflicts/{conflict_id}/resolve", tags=["sync"])
    def resolve_sync_conflict(conflict_id: int, body: dict,
                              user=Depends(current_user),
                              request: Request = None):
        require(user, "sync.manage")
        require(user, "patients.view")
        choice = body.get("choice")
        if choice not in {"keep_local", "apply_remote", "field_merge", "reject"}:
            raise HTTPException(status_code=422, detail="Unsupported resolution choice")
        try:
            status = request.app.state.repos["sync_conflicts"].resolve_patient_conflict_atomic(
                conflict_id, actor=user["username"], choice=choice,
                patients=request.app.state.repos["patients"],
                audit=request.app.state.repos["audit"],
                merged_fields=body.get("merged_fields"),
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        if status == "not_found":
            raise HTTPException(status_code=404, detail="Conflict not found")
        if status == "already_resolved":
            raise HTTPException(status_code=409, detail="Conflict is already resolved")
        return {"ok": True, "conflict_id": conflict_id, "status": status,
                "resolution": choice}

    @app.post("/api/sync/scope-conflicts/reassign", tags=["sync"])
    def reassign_scope_conflict(body: dict, user=Depends(current_user),
                                request: Request = None):
        """Server-authoritative reassignment of a de-scoped patient with pending changes."""
        require(user, "sync.manage")
        require(user, "patients.edit")

        patient_number = (body.get("patient_number") or "").strip()
        target_unit_id = body.get("target_unit_id")
        reason = (body.get("reason") or "Scope conflict administrative reassignment").strip()
        expected_version = body.get("expected_version")

        if not patient_number:
            raise HTTPException(status_code=422, detail="patient_number is required")
        if target_unit_id is None:
            raise HTTPException(status_code=422, detail="target_unit_id is required")
        try:
            target_unit_id = int(target_unit_id)
        except (ValueError, TypeError):
            raise HTTPException(status_code=422, detail="Invalid target_unit_id")

        repos = request.app.state.repos
        db = repos["patients"].db

        # 1. Validate destination department exists and is not root organization
        unit = repos["units"].get(target_unit_id)
        if not unit or unit.kind == "organization":
            raise HTTPException(status_code=422, detail=f"Department #{target_unit_id} does not exist or is inactive")

        # 2. Check user permission over target department (if user is assigned to a specific unit)
        user_unit_id = user.get("unit_id")
        user_role = user.get("role")
        if user_role != "administrator" and user_unit_id is not None:
            # Non-admins must have parent-tree authority over target_unit_id
            allowed = db.execute(
                """
                WITH RECURSIVE allowed(unit_id) AS (
                    SELECT unit_id FROM units WHERE unit_id = ?
                    UNION ALL
                    SELECT u.unit_id FROM units u JOIN allowed a ON u.parent_id = a.unit_id
                ) SELECT 1 FROM allowed WHERE unit_id = ?
                """,
                (user_unit_id, target_unit_id),
            ).fetchone()
            if not allowed:
                raise HTTPException(status_code=403, detail="Not authorized to assign patients to this department")

        # 3. Transactional validation and atomic reassignment
        with db.transaction(immediate=True):
            patient = repos["patients"].get_by_number(patient_number, include_deleted=True)
            if not patient:
                raise HTTPException(status_code=404, detail=f"Patient {patient_number} not found")

            if expected_version is not None and int(patient.version) != int(expected_version):
                raise HTTPException(
                    status_code=409,
                    detail=f"Patient revision changed concurrently (server version: {patient.version}, expected: {expected_version})"
                )

            # Reassignment adds target department and restores record if deleted
            current_depts = set(repos["patient_departments"].departments_for(patient.patient_id))
            if patient.origin_unit_id:
                current_depts.add(patient.origin_unit_id)

            if target_unit_id in current_depts and not patient.deleted:
                # Idempotent response if already assigned and active
                return {
                    "ok": True,
                    "patient_number": patient_number,
                    "target_unit_id": target_unit_id,
                    "version": patient.version,
                    "status": "already_assigned",
                }

            # Update origin or add membership
            if patient.origin_unit_id is None:
                patient.origin_unit_id = target_unit_id
            repos["patient_departments"].set_departments(
                patient.patient_id, sorted(current_depts | {target_unit_id}), by=user["username"]
            )

            # Bump patient update so trg_patients_sync_update captures current department_ids in snapshot
            repos["patients"].update(patient, ["origin_unit_id"])

            if patient.deleted:
                repos["patients"].restore(patient.patient_id)

            # Refresh patient record to obtain new bumped version from triggers
            refreshed = repos["patients"].get_by_number(patient_number)

            # Record audit event
            from app.models import AuditEvent
            repos["audit"].record(AuditEvent(
                action="scope_reassigned",
                entity_type="patient",
                entity_id=patient_number,
                details=f"target_unit_id={target_unit_id}; reason={reason}",
                actor=user["username"],
            ))

            return {
                "ok": True,
                "patient_number": patient_number,
                "target_unit_id": target_unit_id,
                "version": refreshed.version,
                "status": "reassigned",
            }

    @app.get("/api/sync/pull", tags=["sync"])
    def sync_pull(request: Request = None, user=Depends(current_user),
                  since: int = 0, removal_since: int = 0, limit: int = 100,
                  scope_version: int | None = None,
                  device_id: str | None = None):
        require(user, "sync.manage")
        bound_device = _require_bound_sync_device(user, device_id)
        if since < 0 or removal_since < 0:
            raise HTTPException(status_code=422, detail="since and removal_since must be non-negative")
        if limit < 1 or limit > 500:
            raise HTTPException(status_code=422, detail="limit must be between 1 and 500")
        repos = request.app.state.repos
        db = repos["patients"].db
        device = db.execute(
            "SELECT unit_id, scope_version FROM devices WHERE device_id = ? AND revoked_at IS NULL",
            (bound_device,),
        ).fetchone()
        if not device:
            raise HTTPException(
                status_code=403,
                detail={"code": "DEVICE_REVOKED", "message": "This workstation has been revoked by an administrator"}
            )
        if device["unit_id"] is None:
            raise HTTPException(
                status_code=403,
                detail={"code": "DEPARTMENT_REQUIRED", "message": "Workstation must be assigned to a department before syncing"}
            )

        current_scope_version = int(device["scope_version"])
        if scope_version is not None and scope_version < current_scope_version:
            return {
                "reset_required": True,
                "scope_version": current_scope_version,
                "scope_unit_id": int(device["unit_id"]),
                "patients": [],
                "removals": [],
                "cursor": 0,
                "removal_cursor": 0,
                "has_more": False,
                "has_more_removals": False,
            }

        page = repos["patients"].sync_changes_page(
            since=since, limit=limit, device_id=bound_device,
            unit_id=int(device["unit_id"]),
        )
        removals_page = repos["patients"].sync_removals_page(
            since=removal_since, limit=limit, device_id=bound_device,
        )
        return {
            "reset_required": False,
            **page,
            **removals_page,
            "scope_unit_id": int(device["unit_id"]),
            "scope_version": current_scope_version,
        }

    # ----------------------------------------------------------- exchange

    @app.post("/api/exchange/{patient_id}/export", tags=["exchange"])
    def exchange_export(patient_id: int, user=Depends(current_user),
                        patients=Depends(get_patient_service),
                        request: Request = None):
        require(user, "export.data")
        from app.services.exchange import ExchangeService
        svc = ExchangeService(
            patients, facility_name=request.app.state.config.facility_name
            if request.app.state.config else "MedFlow Facility",
        )
        return svc.build_bundle(patient_id)

    # ------------------------------------------------------------- system

    @app.get("/api/health", tags=["system"])
    def health():
        """Minimal public liveness check; disclose no facility or patient data."""
        return {"ok": True}

    @app.get("/api/system/metrics", tags=["system"])
    def system_metrics(user=Depends(current_user), request: Request = None):
        """Operational counts for authorized staff only."""
        require(user, "reports.view")
        repos = request.app.state.repos
        return {
            "facility": request.app.state.config.facility_name
            if request.app.state.config else "MedFlow",
            "patients": repos["patients"].count(),
        }

    # -------------------------------------------------------- web client

    web_dir = Path(__file__).parent / "web"
    if web_dir.exists():
        app.mount("/static", StaticFiles(directory=web_dir), name="static")

        def _page(name: str):
            def handler():
                return HTMLResponse(
                    (web_dir / name).read_text(encoding="utf-8"))
            return handler

        @app.get("/", response_class=HTMLResponse, include_in_schema=False)
        def index():
            return _page("index.html")()

        app.get("/features", response_class=HTMLResponse,
                include_in_schema=False)(_page("features.html"))
        app.get("/security", response_class=HTMLResponse,
                include_in_schema=False)(_page("security.html"))
        app.get("/guide", response_class=HTMLResponse,
                include_in_schema=False)(_page("guide.html"))
        app.get("/login", response_class=HTMLResponse,
                include_in_schema=False)(_page("login.html"))
        app.get("/signup", response_class=HTMLResponse,
                include_in_schema=False)(_page("signup.html"))
        app.get("/app", response_class=HTMLResponse,
                include_in_schema=False)(_page("app.html"))

        @app.get("/auth/google/client-id", include_in_schema=False)
        def google_client_id_endpoint():
            return {"client_id": app.state.google_client_id or ""}

    return app
