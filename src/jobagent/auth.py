"""Neon Auth (Managed Better Auth) for the dashboard.

Neon Auth is a REST service. The dashboard backend uses it to sign users in and to verify the
EdDSA JWTs it issues (15 minute expiry) against the branch JWKS. A valid token only proves who the
user is; the dashboard must still check its own allowlist before showing anything.
"""

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx
import jwt

from jobagent.settings import Settings


class AuthError(Exception):
    pass


@dataclass(frozen=True)
class AuthUser:
    id: str
    email: str
    name: str | None = None


class NeonAuth:
    def __init__(self, settings: Settings, *, origin: str = "http://localhost:8000"):
        if not settings.neon_auth_base_url or not settings.neon_auth_jwks_url:
            raise RuntimeError(
                "Neon Auth is not configured: NEON_AUTH_BASE_URL / NEON_AUTH_JWKS_URL"
            )
        self.base_url = settings.neon_auth_base_url.rstrip("/")
        parts = urlsplit(self.base_url)
        # Issuer and audience of the tokens are the origin of the Auth URL.
        self.issuer = f"{parts.scheme}://{parts.netloc}"
        # Neon Auth only answers requests from a trusted origin (localhost is pre-approved).
        self._headers = {"Origin": origin}
        self._jwks = jwt.PyJWKClient(settings.neon_auth_jwks_url)

    def _post(self, path: str, payload: dict[str, Any]) -> httpx.Response:
        return httpx.post(
            f"{self.base_url}{path}", json=payload, headers=self._headers, timeout=15.0
        )

    def sign_up_email(self, email: str, password: str, name: str) -> AuthUser:
        resp = self._post("/sign-up/email", {"email": email, "password": password, "name": name})
        return self._user(resp)

    def sign_in_email(self, email: str, password: str) -> tuple[AuthUser, httpx.Cookies]:
        """Returns the user and the session cookies to send on later calls."""
        resp = self._post("/sign-in/email", {"email": email, "password": password})
        user = self._user(resp)
        cookies = httpx.Cookies()
        for cookie in resp.cookies.jar:
            cookies.jar.set_cookie(cookie)
        return user, cookies

    def get_session(self, cookies: httpx.Cookies) -> AuthUser | None:
        resp = httpx.get(
            f"{self.base_url}/get-session", cookies=cookies, headers=self._headers, timeout=15.0
        )
        data = resp.json() if resp.status_code == 200 else None
        return self._user_from(data["user"]) if data else None

    def get_token(self, cookies: httpx.Cookies) -> str:
        """Exchange a session for a short-lived JWT."""
        resp = httpx.get(
            f"{self.base_url}/token", cookies=cookies, headers=self._headers, timeout=15.0
        )
        if resp.status_code != 200 or "token" not in resp.json():
            raise AuthError(f"could not get token: HTTP {resp.status_code}")
        return resp.json()["token"]

    def verify_token(self, token: str) -> AuthUser:
        try:
            key = self._jwks.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                key.key,
                algorithms=["EdDSA"],
                issuer=self.issuer,
                audience=self.issuer,
                options={"require": ["exp", "iat", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise AuthError(f"invalid token: {exc}") from exc
        return AuthUser(id=claims["sub"], email=claims.get("email", ""), name=claims.get("name"))

    @staticmethod
    def _user_from(data: dict[str, Any]) -> AuthUser:
        return AuthUser(id=data["id"], email=data["email"], name=data.get("name"))

    def _user(self, resp: httpx.Response) -> AuthUser:
        if resp.status_code != 200:
            try:
                message = resp.json().get("message", resp.text)
            except ValueError:
                message = resp.text
            raise AuthError(f"HTTP {resp.status_code}: {message}")
        return self._user_from(resp.json()["user"])
