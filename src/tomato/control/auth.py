"""Who may use the admin API: `admin` may do anything, `judge` is the limited test login.

People log in with a password and get a signed cookie. Scripts send ADMIN_TOKEN instead,
which counts as `admin`.
"""

import base64
import hashlib
import hmac
import json
import logging
import time
from collections import defaultdict, deque
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, SecretStr

from tomato.shared.config import Settings

logger = logging.getLogger(__name__)

Role = Literal["admin", "judge"]

COOKIE = "tomato_session"
SESSION_S = 12 * 3600
MAX_FAILURES = 10  # wrong passwords per account and minute


class Accounts:
    def __init__(self, settings: Settings):
        passwords: dict[Role, SecretStr] = {
            "admin": settings.admin_password, "judge": settings.judge_password}
        # An account without a password does not exist.
        self._passwords = {
            role: secret.get_secret_value() for role, secret in passwords.items()
            if secret.get_secret_value()
        }
        self._token = settings.admin_token.get_secret_value()
        self._failures: defaultdict[Role, deque[float]] = defaultdict(deque)

    @property
    def any(self) -> bool:
        return bool(self._passwords or self._token)

    def log_in(self, username: str, password: str) -> Role | None:
        expected = self._passwords.get(username)
        if expected is None:
            return None
        failures = self._failures[username]
        while failures and failures[0] < time.monotonic() - 60:
            failures.popleft()
        if len(failures) >= MAX_FAILURES:
            raise HTTPException(429, "Too many wrong passwords. Try again in a minute.")
        if not _same(password, expected):
            failures.append(time.monotonic())
            logger.warning("login failed account=%s", username)
            return None
        failures.clear()
        return username

    def role_of_token(self, token: str) -> Role | None:
        return "admin" if self._token and _same(token, self._token) else None

    def new_session(self, role: Role) -> str:
        content = base64.urlsafe_b64encode(
            json.dumps({"role": role, "expires": int(time.time()) + SESSION_S}).encode()).decode()
        return f"{content}.{self._sign(role, content)}"

    def role_of_session(self, session: str) -> Role | None:
        content, _, signature = session.partition(".")
        try:
            claims = json.loads(base64.urlsafe_b64decode(content))
            role, expires = claims["role"], claims["expires"]
            if role in self._passwords and _same(signature, self._sign(role, content)):
                return role if time.time() < expires else None
        except (ValueError, TypeError, KeyError):
            pass
        return None

    def _sign(self, role: Role, content: str) -> str:
        # Signed with the account's own password, so changing it ends its sessions, and the
        # published judge password is no help in forging an admin session.
        key = hashlib.sha256(f"tomato-session:{self._passwords[role]}".encode()).digest()
        return hmac.new(key, content.encode(), hashlib.sha256).hexdigest()


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


_bearer = HTTPBearer(auto_error=False)


def current_role(
    request: Request, sent: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
) -> Role:
    accounts: Accounts = request.app.state.accounts
    if not accounts.any:
        raise HTTPException(503, "Set ADMIN_PASSWORD or ADMIN_TOKEN to use the admin API")
    if sent:
        role = accounts.role_of_token(sent.credentials)
    else:
        role = accounts.role_of_session(request.cookies.get(COOKIE, ""))
    if role is None:
        raise HTTPException(401, "Log in first")
    return role


CurrentRole = Annotated[Role, Depends(current_role)]


class Login(BaseModel):
    username: str
    password: str


router = APIRouter(prefix="/admin")


@router.post("/login")
async def log_in(body: Login, request: Request, response: Response) -> dict:
    accounts: Accounts = request.app.state.accounts
    role = accounts.log_in(body.username.strip().lower(), body.password)
    if role is None:
        raise HTTPException(401, "Wrong username or password")
    # Behind a host's proxy the request itself is plain HTTP, so look at what the browser used.
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
    response.set_cookie(COOKIE, accounts.new_session(role), max_age=SESSION_S, httponly=True,
                        samesite="strict", secure=scheme.startswith("https"))
    return {"role": role}


@router.post("/logout")
async def log_out(response: Response) -> dict:
    response.delete_cookie(COOKIE)
    return {}


@router.get("/me")
async def who_am_i(role: CurrentRole) -> dict:
    return {"role": role}
