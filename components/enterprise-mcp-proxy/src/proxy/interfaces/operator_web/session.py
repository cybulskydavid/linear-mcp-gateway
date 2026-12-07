"""Who is at the operator's pages: the sign-in under way, and the session it leads to.

Both are signed cookies scoped to `/operator`. Nothing about them is kept in this process.
"""

from __future__ import annotations

import hmac
import re
from typing import Any
from urllib.parse import quote, urlsplit

from fastapi import Request
from fastapi.responses import Response
from itsdangerous import BadSignature, URLSafeTimedSerializer

from proxy.identity.oidc import OperatorPrincipal
from proxy.identity.persons import person_name
from proxy.interfaces.operator_web import views
from proxy.settings import ProxySettings

SESSION_COOKIE = "operator_session"
LOGIN_COOKIE = "operator_login"
_COOKIE_PATH = "/operator"
_LOGIN_SECONDS = 600
# A page of the operator's a sign-in may lead back to: a path under `/operator`, and nothing that
# could take the browser to another site or carry anything but a page's name.
_RETURN_PATH = re.compile(r"/operator(?:/(?!\.\.?(?:/|$))[A-Za-z0-9._~-]+)*")


def same_token(sent: object, expected: object) -> bool:
    """Whether a token a browser sent is the one expected, compared in constant time.

    Anything a browser sends is compared as UTF-8: `hmac.compare_digest` refuses text that is not
    ASCII, and a refusal there would be an error page rather than a mismatch.
    """
    return hmac.compare_digest(str(sent).encode(), str(expected).encode())


def sign_in_first(path: str) -> Response:
    """Send someone who is not signed in to the sign-in, which brings them back to `path`."""
    return views.redirect(f"/operator/login?next={quote(path, safe='/')}")


def return_path(path: object) -> str:
    """Where a sign-in leads: `path` if it is one of the operator's pages, the queue otherwise."""
    if isinstance(path, str) and _RETURN_PATH.fullmatch(path):
        return path
    return "/operator"


class _Signer:
    """Signed, expiring cookie values: readable by the browser, unforgeable without the secret.

    Each value is bound to a purpose, so a sign-in cookie can never pass for a session cookie or
    the other way round.
    """

    def __init__(self, secret: str) -> None:
        self._secret = secret

    def _serializer(self, purpose: str) -> URLSafeTimedSerializer:
        return URLSafeTimedSerializer(self._secret, salt=f"operator-{purpose}")

    def dump(self, purpose: str, payload: dict[str, Any]) -> str:
        return self._serializer(purpose).dumps(payload)

    def load(self, purpose: str, value: str | None, *, max_age: int) -> dict[str, Any] | None:
        if not value:
            return None
        try:
            payload = self._serializer(purpose).loads(value, max_age=max_age)
        except BadSignature:  # A bad signature, or an expired one.
            return None
        return payload if isinstance(payload, dict) else None


class OperatorSessions:
    def __init__(self, settings: ProxySettings) -> None:
        self._signer = _Signer(settings.operator_session_secret.get_secret_value())
        # The scheme as a URL parser reads it, so `HTTPS://` is HTTPS too.
        self._secure = urlsplit(settings.public_base_url).scheme == "https"
        self._seconds = settings.operator_session_seconds
        self._issuer = settings.operator_issuer

    def _set_cookie(self, response: Response, name: str, value: str, max_age: int) -> None:
        response.set_cookie(
            name,
            value,
            max_age=max_age,
            path=_COOKIE_PATH,
            httponly=True,
            secure=self._secure,
            samesite="lax",
        )

    def start_login(self, response: Response, started: dict[str, Any]) -> None:
        token = self._signer.dump("login", started)
        self._set_cookie(response, LOGIN_COOKIE, token, _LOGIN_SECONDS)

    def started_login(self, request: Request) -> dict[str, Any] | None:
        return self._signer.load(
            "login", request.cookies.get(LOGIN_COOKIE), max_age=_LOGIN_SECONDS
        )

    def end_login(self, response: Response) -> None:
        response.delete_cookie(LOGIN_COOKIE, path=_COOKIE_PATH)

    def start(self, response: Response, principal: OperatorPrincipal) -> None:
        session = {
            "iss": self._issuer,
            "sub": principal.subject,
            "name": principal.name,
            "csrf": principal.csrf,
        }
        token = self._signer.dump("session", session)
        self._set_cookie(response, SESSION_COOKIE, token, self._seconds)

    def end(self, response: Response) -> None:
        response.delete_cookie(SESSION_COOKIE, path=_COOKIE_PATH)

    def signed_in(self, request: Request) -> OperatorPrincipal | None:
        payload = self._signer.load(
            "session", request.cookies.get(SESSION_COOKIE), max_age=self._seconds
        )
        # A session from before the realm was changed is of somebody there, not here.
        if payload is None or payload.get("iss") != self._issuer:
            return None
        return OperatorPrincipal(subject=payload["sub"], name=payload["name"], csrf=payload["csrf"])

    def sent_by(self, request: Request, csrf: str) -> OperatorPrincipal | Response:
        """Who sent a form, or the answer to give when no session of theirs did."""
        principal = self.signed_in(request)
        if principal is None:
            return views.redirect("/operator/login")
        if not same_token(csrf, principal.csrf):
            return views.page(
                "Not recorded",
                "<p>This form did not come from your session.</p>",
                status_code=403,
                who=principal.name,
            )
        return principal

    def filed_under(self, principal: OperatorPrincipal) -> str:
        """The name this operator's decisions are recorded under."""
        return person_name("oidc", self._issuer, principal.subject)
