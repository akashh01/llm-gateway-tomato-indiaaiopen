"""Who may use the admin API: `admin` may do anything, a team's login only sees its own team.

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
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, SecretStr

from tomato.shared.config import Settings

logger = logging.getLogger(__name__)

ADMIN = "admin"

COOKIE = "tomato_session"
SESSION_S = 12 * 3600
MAX_FAILURES = 10  # wrong passwords per account and minute


@dataclass(frozen=True)
class User:
    name: str
    team_id: UUID | None  # None = the admin, who sees every team

    @property
    def is_admin(self) -> bool:
        return self.team_id is None


class Accounts:
    def __init__(self, settings: Settings, teams: dict[str, UUID]):
        """`teams` are the usernames of teams, and which team each one belongs to."""
        self._teams = teams
        passwords: dict[str, SecretStr] = {ADMIN: settings.admin_password} | {
            name: getattr(settings, f"{name}_password") for name in teams}
        # An account without a password does not exist.
        self._passwords = {
            name: secret.get_secret_value() for name, secret in passwords.items()
            if secret.get_secret_value()
        }
        self._token = settings.admin_token.get_secret_value()
        self._failures: defaultdict[str, deque[float]] = defaultdict(deque)

    @property
    def any(self) -> bool:
        return bool(self._passwords or self._token)

    def log_in(self, username: str, password: str) -> User | None:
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
        return self._user(username)

    def _user(self, name: str) -> User:
        return User(name, None if name == ADMIN else self._teams[name])

    def user_of_token(self, token: str) -> User | None:
        return self._user(ADMIN) if self._token and _same(token, self._token) else None

    def new_session(self, user: User) -> str:
        claims = {"user": user.name, "expires": int(time.time()) + SESSION_S}
        content = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
        return f"{content}.{self._sign(user.name, content)}"

    def user_of_session(self, session: str) -> User | None:
        content, _, signature = session.partition(".")
        try:
            claims = json.loads(base64.urlsafe_b64decode(content))
            name, expires = claims["user"], claims["expires"]
            if name in self._passwords and _same(signature, self._sign(name, content)):
                return self._user(name) if time.time() < expires else None
        except (ValueError, TypeError, KeyError):
            pass
        return None

    def _sign(self, name: str, content: str) -> str:
        # Signed with the account's own password, so changing it ends its sessions, and a
        # team's password is no help in forging an admin session.
        key = hashlib.sha256(f"tomato-session:{self._passwords[name]}".encode()).digest()
        return hmac.new(key, content.encode(), hashlib.sha256).hexdigest()


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


_bearer = HTTPBearer(auto_error=False)


def current_user(
    request: Request, sent: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
) -> User:
    accounts: Accounts = request.app.state.accounts
    if not accounts.any:
        raise HTTPException(503, "Set ADMIN_PASSWORD or ADMIN_TOKEN to use the admin API")
    if sent:
        user = accounts.user_of_token(sent.credentials)
    else:
        user = accounts.user_of_session(request.cookies.get(COOKIE, ""))
    if user is None:
        raise HTTPException(401, "Log in first")
    return user


CurrentUser = Annotated[User, Depends(current_user)]


def _about(user: User) -> dict:
    return {"username": user.name, "is_admin": user.is_admin}


class Login(BaseModel):
    username: str
    password: str


router = APIRouter(prefix="/admin")


@router.post("/login")
async def log_in(body: Login, request: Request, response: Response) -> dict:
    accounts: Accounts = request.app.state.accounts
    user = accounts.log_in(body.username.strip().lower(), body.password)
    if user is None:
        raise HTTPException(401, "Wrong username or password")
    # Behind a host's proxy the request itself is plain HTTP, so look at what the browser used.
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
    response.set_cookie(COOKIE, accounts.new_session(user), max_age=SESSION_S, httponly=True,
                        samesite="strict", secure=scheme.startswith("https"))
    return _about(user)


@router.post("/logout")
async def log_out(response: Response) -> dict:
    response.delete_cookie(COOKIE)
    return {}


@router.get("/me")
async def who_am_i(user: CurrentUser) -> dict:
    return _about(user)
