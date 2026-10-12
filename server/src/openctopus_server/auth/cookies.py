from fastapi.responses import JSONResponse, Response

from openctopus_server.config import get_settings

COOKIE_NAME = "openoctopus_session"
_COOKIE_MAX_AGE = 60 * 60 * 24 * 30  # 30 days, matches JWT exp


def set_auth_cookie(response: JSONResponse, jwt: str) -> None:
    settings = get_settings()
    response.set_cookie(
        key=COOKIE_NAME,
        value=jwt,
        httponly=True,
        samesite="lax",  # OAuth returns through a top-level GET from the provider.
        secure=settings.cookie_secure,
        path="/",
        max_age=_COOKIE_MAX_AGE,
    )


def clear_auth_cookie(response: Response) -> None:
    response.delete_cookie(key=COOKIE_NAME, path="/")
