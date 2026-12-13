"""Exercise the development stack's Keycloak realm end to end.

An agent signs in with the MCP SDK's authorization-code flow and reads the policy; then the realm's
operator signs in to the gateway's pages through its OpenID Connect client, and is refused as an
agent.
"""

import asyncio
import base64
import hashlib
import os
import secrets
from html.parser import HTMLParser
from http.cookiejar import CookieJar, DefaultCookiePolicy
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

import httpx2
from mcp import Client
from mcp.client.auth import AuthorizationCodeResult, OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata, OAuthToken
from proxy.core.policy import POLICY_URI, PolicyResourceResponse
from pydantic import AnyUrl

KEYCLOAK = "http://127.0.0.1:8080"
REALM = "linear-local"
REALM_URL = f"{KEYCLOAK}/realms/{REALM}"
GATEWAY = "http://127.0.0.1:8000"
MCP_URL = f"{GATEWAY}/mcp/"
REDIRECT_URI = "http://127.0.0.1:8181/callback"
USERNAME = "mcp-oauth-e2e"


class MemoryStorage:
    def __init__(self) -> None:
        self.client_info = OAuthClientInformationFull(
            client_id="claude-code", token_endpoint_auth_method="none"
        )
        self.tokens: OAuthToken | None = None

    async def get_tokens(self) -> OAuthToken | None:
        return self.tokens

    async def set_tokens(self, tokens: OAuthToken) -> None:
        self.tokens = tokens

    async def get_client_info(self) -> OAuthClientInformationFull:
        return self.client_info

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        self.client_info = client_info


class LoginForm(HTMLParser):
    action: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "form" and attributes.get("id") == "kc-form-login":
            self.action = attributes.get("action")


async def create_user(http: httpx2.AsyncClient, password: str) -> None:
    # The admin grant only provisions a user in the disposable realm. The MCP client uses PKCE.
    token = await http.post(
        f"{KEYCLOAK}/realms/master/protocol/openid-connect/token",
        data={
            "grant_type": "password",
            "client_id": "admin-cli",
            "username": "admin",
            "password": os.environ["KC_LOCAL_PASSWORD"],
        },
    )
    token.raise_for_status()
    created = await http.post(
        f"{KEYCLOAK}/admin/realms/{REALM}/users",
        headers={"Authorization": f"Bearer {token.json()['access_token']}"},
        json={
            "username": USERNAME,
            "enabled": True,
            "emailVerified": True,
            "email": "mcp-oauth-e2e@example.test",
            "firstName": "MCP",
            "lastName": "E2E",
            "credentials": [{"type": "password", "value": password, "temporary": False}],
        },
    )
    created.raise_for_status()


def local_browser() -> httpx2.AsyncClient:
    # Browsers accept Secure cookies on loopback HTTP. This client only visits the local stack.
    cookies = CookieJar(policy=DefaultCookiePolicy(secure_protocols=("http", "https")))
    return httpx2.AsyncClient(cookies=cookies)


async def visit(browser: httpx2.AsyncClient, method: str, url: str, **data: str) -> httpx2.Response:
    request = httpx2.Request(method, url, data=data or None)
    browser.cookies.set_cookie_header(request)
    return await browser.send(request)


async def submit_login(
    browser: httpx2.AsyncClient, url: str, username: str, password: str
) -> httpx2.Response:
    """Opens Keycloak's login page at `url` and signs in; returns Keycloak's answer to the form."""
    assert url.startswith(f"{REALM_URL}/"), "Unexpected OAuth issuer"
    page = await visit(browser, "GET", url)
    if page.is_redirect:
        error = parse_qs(urlsplit(page.headers["location"]).query).get("error", ["unknown"])
        raise RuntimeError(f"Keycloak refused authorization before login: {error[0]}")
    page.raise_for_status()
    form = LoginForm()
    form.feed(page.text)
    assert form.action, "Keycloak did not present a login form"
    action = urljoin(str(page.url), form.action)
    assert action.startswith(f"{REALM_URL}/"), "Unexpected login target"
    login = await visit(browser, "POST", action, username=username, password=password)
    assert login.is_redirect, f"Keycloak login did not redirect (HTTP {login.status_code})"
    return login


async def keycloak_login(url: str, password: str) -> AuthorizationCodeResult:
    async with local_browser() as browser:
        login = await submit_login(browser, url, USERNAME, password)

    target = urlsplit(login.headers["location"])
    assert target._replace(query="").geturl() == REDIRECT_URI, "Unexpected OAuth callback"
    params = parse_qs(target.query)
    assert "code" in params and "state" in params, "OAuth callback did not return a code"
    return AuthorizationCodeResult(
        code=params["code"][0], state=params["state"][0], iss=params.get("iss", [None])[0]
    )


async def read_policy() -> None:
    password = secrets.token_urlsafe(24)
    async with httpx2.AsyncClient() as admin:
        await create_user(admin, password)

    callback: AuthorizationCodeResult | None = None

    async def sign_in(url: str) -> None:
        nonlocal callback
        callback = await keycloak_login(url, password)

    async def receive_callback() -> AuthorizationCodeResult:
        assert callback is not None, "Missing OAuth callback"
        return callback

    auth = OAuthClientProvider(
        MCP_URL,
        OAuthClientMetadata(
            redirect_uris=[AnyUrl(REDIRECT_URI)],
            scope="linear-gateway",
            grant_types=["authorization_code"],
            token_endpoint_auth_method="none",
        ),
        MemoryStorage(),
        redirect_handler=sign_in,
        callback_handler=receive_callback,
    )
    async with (
        httpx2.AsyncClient(auth=auth) as http,
        Client(streamable_http_client(MCP_URL, http_client=http)) as client,
    ):
        result = await client.call_tool("read_policy", {})
        assert not result.is_error, "The gateway refused the authenticated tool call"
        policy = PolicyResourceResponse.model_validate(result.structured_content)
        assert policy.uri == POLICY_URI and policy.content, "Unexpected policy response"
        assert policy.run_id, "The gateway started no run for the policy read"
    assert callback is not None, "The client did not sign in through Keycloak"


async def operator_sign_in() -> None:
    """The realm's `operator` signs in to the gateway's pages and is recognised as an operator."""
    async with local_browser() as browser:
        started = await visit(browser, "GET", f"{GATEWAY}/operator/login")
        assert started.status_code == 303, f"Sign-in did not start (HTTP {started.status_code})"  # noqa: PLR2004 - the HTTP status the check expects
        login = await submit_login(
            browser, started.headers["location"], "operator", os.environ["DEV_USER_PASSWORD"]
        )
        target = login.headers["location"]
        assert target.startswith(f"{GATEWAY}/operator/callback?"), "Unexpected sign-in callback"
        signed_in = await visit(browser, "GET", target)
        assert signed_in.status_code == 303, f"Sign-in was refused (HTTP {signed_in.status_code})"  # noqa: PLR2004 - the HTTP status the check expects
        page = await visit(browser, "GET", f"{GATEWAY}/operator")
        assert page.status_code == 200 and "Signed in as operator" in page.text, (  # noqa: PLR2004 - the HTTP status the check expects
            "The operator page did not recognise the operator"
        )


async def operator_is_no_agent() -> None:
    """The realm's `operator` signs in to the MCP client as well, and the gateway refuses the
    access token: an account that decides on proposals cannot make them, whatever subject the
    realm gives it in each client."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    state = secrets.token_urlsafe(16)
    query = urlencode(
        {
            "response_type": "code",
            "client_id": "claude-code",
            "redirect_uri": REDIRECT_URI,
            "scope": "linear-gateway",
            "state": state,
            "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
            "code_challenge_method": "S256",
        }
    )
    async with local_browser() as browser:
        login = await submit_login(
            browser,
            f"{REALM_URL}/protocol/openid-connect/auth?{query}",
            "operator",
            os.environ["DEV_USER_PASSWORD"],
        )
    params = parse_qs(urlsplit(login.headers["location"]).query)
    assert params.get("state") == [state] and "code" in params, "OAuth callback returned no code"
    async with httpx2.AsyncClient() as http:
        issued = await http.post(
            f"{REALM_URL}/protocol/openid-connect/token",
            data={
                "grant_type": "authorization_code",
                "client_id": "claude-code",
                "code": params["code"][0],
                "redirect_uri": REDIRECT_URI,
                "code_verifier": verifier,
            },
        )
        issued.raise_for_status()
        answer = await http.post(
            MCP_URL,
            headers={
                "Authorization": f"Bearer {issued.json()['access_token']}",
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
    assert answer.status_code == 403 and "decides on proposals" in answer.text, (  # noqa: PLR2004 - the HTTP status the check expects
        f"The operator's account was not refused as an agent (HTTP {answer.status_code})"
    )


async def main() -> None:
    await read_policy()
    await operator_sign_in()
    await operator_is_no_agent()


if __name__ == "__main__":
    asyncio.run(main())
    print(
        "Agent OAuth with read_policy, operator sign-in, and the operator refused as an agent, "
        "passed against Keycloak."
    )
