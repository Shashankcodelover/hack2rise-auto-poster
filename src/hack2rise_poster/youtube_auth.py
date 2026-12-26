"""One-time YouTube sign-in on your own computer: prints the YT_REFRESH_TOKEN to save as a GitHub secret.

Google's flow for installed apps: a local page on 127.0.0.1 receives the sign-in result (no copy-pasting
codes), protected by PKCE and a random state value. Needs the OAuth client of type "Desktop app"
(YT_CLIENT_ID / YT_CLIENT_SECRET). Nothing is stored: the token is printed once for you to copy.
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import secrets
import threading
import webbrowser
from collections.abc import Callable
from urllib.parse import parse_qs, urlencode, urlparse

import requests

from .adapters.base import make_session, safe_json, short_body
from .adapters.youtube import SCOPES, TOKEN_URL

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"


class AuthError(Exception):
    pass


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)[:96]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode()
    return verifier, challenge


def auth_url(client_id: str, redirect_uri: str, state: str, challenge: str) -> str:
    query = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",  # ask for a refresh token
        "prompt": "consent",  # always return one, even if you signed in before
        "include_granted_scopes": "true",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return f"{AUTH_URL}?{urlencode(query)}"


def exchange_code(
    session: requests.Session, client_id: str, client_secret: str, code: str, verifier: str, redirect_uri: str
) -> str:
    resp = session.post(TOKEN_URL, timeout=30, data={
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "code_verifier": verifier,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    })
    data = safe_json(resp)
    if not resp.ok:
        raise AuthError(f"Google refused the sign-in code: HTTP {resp.status_code} ({short_body(resp)})")
    token = data.get("refresh_token")
    if not token:
        raise AuthError("Google returned no refresh token: remove the app's access at myaccount.google.com/permissions "
                        "and run this again")
    scopes = str(data.get("scope", ""))
    if "youtube.upload" not in scopes:
        raise AuthError("the sign-in did not include upload permission: tick every box on Google's consent page")
    return str(token)


class _Receiver(http.server.BaseHTTPRequestHandler):
    result: dict[str, str] = {}
    done = threading.Event()

    def do_GET(self) -> None:  # noqa: N802 - http.server's method name
        query = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
        if "code" not in query and "error" not in query:
            self.send_response(404)
            self.end_headers()
            return
        type(self).result.update(query)
        ok = "code" in query
        body = ("<h2>Done. You can close this tab and go back to the terminal.</h2>" if ok
                else f"<h2>Sign-in was not completed: {query.get('error', 'unknown')}.</h2>")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))
        type(self).done.set()

    def log_message(self, *args) -> None:  # keep the terminal clean
        return


def get_refresh_token(
    client_id: str,
    client_secret: str,
    *,
    session: requests.Session | None = None,
    open_browser: Callable[[str], object] = webbrowser.open,
    say: Callable[[str], None] = print,
    timeout: float = 300,
) -> str:
    session = session or make_session()
    verifier, challenge = pkce_pair()
    state = secrets.token_urlsafe(24)

    class Receiver(_Receiver):
        result: dict[str, str] = {}
        done = threading.Event()

    server = http.server.HTTPServer(("127.0.0.1", 0), Receiver)
    redirect_uri = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = auth_url(client_id, redirect_uri, state, challenge)
        say("\nOpen this link, sign in with the Google account that owns your YouTube channel and allow access:\n")
        say(url + "\n")
        try:
            open_browser(url)
        except Exception as exc:  # no browser on this machine: the printed link still works
            say(f"(could not open a browser automatically: {exc}; open the link above yourself)")
        say("Google may say the app is unverified: click Advanced -> Go to (your app). It is your own app.\n")
        if not Receiver.done.wait(timeout):
            raise AuthError(f"no sign-in within {int(timeout // 60)} minutes: run the command again")
    finally:
        server.shutdown()
        server.server_close()
    result = Receiver.result
    if result.get("state") != state:
        raise AuthError("the sign-in reply did not match this request (state mismatch): run the command again")
    if "error" in result:
        raise AuthError(f"sign-in was not completed: {result['error']}")
    return exchange_code(session, client_id, client_secret, result["code"], verifier, redirect_uri)
