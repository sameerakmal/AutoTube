import hashlib
import secrets
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr

COOKIE = "autotube_dashboard"
LIFETIME = 8 * 60 * 60
NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
router = APIRouter(prefix="/dashboard/session", tags=["dashboard session"])


class DashboardSessions:
    """Process-local operator sessions. Restarting the server signs out all browsers."""

    def __init__(self) -> None:
        self.sessions: dict[bytes, float] = {}
        self.failures: list[float] = []
        self.lock = Lock()

    def start(self, given: str, expected: str) -> str:
        now = monotonic()
        with self.lock:
            self.failures = [attempt for attempt in self.failures if attempt > now - 60]
            if len(self.failures) >= 8:
                raise HTTPException(429, "Too many sign-in attempts. Try again in one minute.")
            if not secrets.compare_digest(given.encode(), expected.encode()):
                self.failures.append(now)
                raise HTTPException(401, "The dashboard password is incorrect.")
            self.sessions = {key: expires for key, expires in self.sessions.items() if expires > now}
            if len(self.sessions) >= 32:
                self.sessions.pop(next(iter(self.sessions)))
            token = secrets.token_urlsafe(32)
            self.sessions[self.digest(token)] = now + LIFETIME
            return token

    @staticmethod
    def digest(token: str) -> bytes:
        return hashlib.sha256(token.encode()).digest()

    def valid(self, token: str) -> bool:
        with self.lock:
            return self.sessions.get(self.digest(token), 0) > monotonic()

    def end(self, token: str) -> None:
        with self.lock:
            self.sessions.pop(self.digest(token), None)


def require_browser_request(request: Request) -> None:
    origin = request.headers.get("origin")
    if request.headers.get("x-autotube-dashboard") != "1" or not origin:
        raise HTTPException(403, "A same-origin dashboard request is required.")
    try:
        parsed = urlsplit(origin)
    except ValueError:
        raise HTTPException(403, "A same-origin dashboard request is required.") from None
    expected = (request.url.scheme, request.url.netloc)
    if (parsed.scheme, parsed.netloc) != expected or parsed.path or parsed.query or parsed.fragment:
        raise HTTPException(403, "A same-origin dashboard request is required.")


def dashboard_session_valid(request: Request) -> bool:
    token = request.cookies.get(COOKIE, "")
    return bool(token and request.app.state.dashboard_sessions.valid(token))


class SignIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    password: SecretStr = Field(min_length=1, max_length=512)


@router.get("")
def status(request: Request, response: Response) -> dict:
    response.headers.update(NO_STORE)
    return {"authenticated": dashboard_session_valid(request),
            "configured": request.app.state.config.dashboard_password is not None}


@router.post("")
def sign_in(form: SignIn, request: Request, response: Response) -> dict:
    require_browser_request(request)
    config = request.app.state.config
    password = config.dashboard_password
    if password is None:
        raise HTTPException(503, "Dashboard sign-in is not configured on the server.")
    secure = request.url.scheme == "https"
    if not secure and request.url.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise HTTPException(403, "Dashboard sign-in requires HTTPS outside loopback.")
    sessions = request.app.state.dashboard_sessions
    token = sessions.start(form.password.get_secret_value(), password.get_secret_value())
    sessions.end(request.cookies.get(COOKIE, ""))
    response.headers.update(NO_STORE)
    response.set_cookie(COOKIE, token, max_age=LIFETIME, httponly=True, secure=secure,
                        samesite="strict", path="/api/v1")
    return {"authenticated": True, "configured": True}


@router.delete("")
def sign_out(request: Request) -> Response:
    require_browser_request(request)
    request.app.state.dashboard_sessions.end(request.cookies.get(COOKIE, ""))
    response = Response(status_code=204, headers=NO_STORE)
    response.delete_cookie(COOKIE, path="/api/v1", httponly=True, samesite="strict",
                           secure=request.url.scheme == "https")
    return response
