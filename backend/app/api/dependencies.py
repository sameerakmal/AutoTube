from secrets import compare_digest
from typing import Annotated, Iterator

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.api.dashboard_auth import dashboard_session_valid, require_browser_request

bearer = HTTPBearer(auto_error=False)


def require_admin(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> None:
    path = request.url.path
    dashboard_scope = (
        path == "/api/v1/dashboard" or path.startswith("/api/v1/dashboard/")
        or path == "/api/v1/videos" or path.startswith("/api/v1/videos/")
        or (request.method == "GET" and path == "/api/v1/youtube/status")
    )
    if credentials is None and dashboard_scope and dashboard_session_valid(request):
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            require_browser_request(request)
        request.state.dashboard_authenticated = True
        return

    token = request.app.state.config.admin_token
    if (not token or not token.get_secret_value()) and not (
        dashboard_scope and request.app.state.config.dashboard_password
    ):
        raise HTTPException(status_code=503, detail="Admin access is not configured")

    if credentials is None or token is None or not compare_digest(
        credentials.credentials.encode("utf-8"), token.get_secret_value().encode("utf-8")
    ):
        raise HTTPException(
            status_code=401,
            detail="Valid admin credentials are required",
            headers={"WWW-Authenticate": "Bearer"},
        )


def database_session(request: Request) -> Iterator[Session]:
    with Session(request.app.state.engine) as session:
        yield session


DatabaseSession = Annotated[Session, Depends(database_session)]
