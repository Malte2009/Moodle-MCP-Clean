"""Password and consent page for the local MCP OAuth server."""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import logging
import re
import secrets
import time
from collections import OrderedDict, deque
from math import ceil
from typing import Any
from urllib.parse import parse_qs, urlsplit

from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

logger = logging.getLogger(__name__)

_CSRF_COOKIE = "__Host-mcp-login-csrf"
_MAX_FORM_BYTES = 8192
_MAX_PASSWORD_BYTES = 512
_MAX_FAILED_ATTEMPTS = 5
_ATTEMPT_WINDOW_SECONDS = 300
_MAX_RATE_LIMIT_SOURCES = 1024

_KNOWN_SCOPES = {
    "moodle:read": "Read Moodle courses, course materials, assignments, and files.",
    "webuntis:read": "Read the WebUntis timetable, exams, homework, private inbox messages, and class-register teaching content.",
}
_LOGIN_STYLE = """
body {
  margin: 0;
  color: #172033;
  background: #f5f7fa;
  font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  line-height: 1.55;
}
main {
  box-sizing: border-box;
  max-width: 42rem;
  margin: clamp(1.5rem, 8vh, 4rem) auto;
  padding: clamp(1.5rem, 6vw, 3rem);
  border: 1px solid #d8dee8;
  border-radius: 1rem;
  background: #fff;
}
h1 {
  margin-top: 0;
  line-height: 1.2;
}
li {
  margin-block: 0.5rem;
}
label {
  display: block;
  margin-block: 1.5rem 0.4rem;
  font-weight: 600;
}
input, button {
  box-sizing: border-box;
  width: 100%;
  min-height: 2.9rem;
  border: 1px solid #687386;
  border-radius: 0.45rem;
  font: inherit;
}
input {
  padding: 0.6rem 0.75rem;
}
button {
  margin-top: 1rem;
  padding: 0.65rem 1rem;
  color: #fff;
  border-color: #214f9a;
  background: #214f9a;
  font-weight: 650;
  cursor: pointer;
}
input:focus-visible, button:focus-visible {
  outline: 3px solid #78a9f5;
  outline-offset: 2px;
}
[role="alert"] {
  padding: 0.7rem;
  border-left: 3px solid #ad2525;
  background: #fff2f2;
}
@media (max-width: 40rem) {
  body {
    background: #fff;
  }
  main {
    min-height: 100vh;
    margin: 0 auto;
    border: 0;
    border-radius: 0;
  }
}
"""
_STYLE_HASH = base64.b64encode(hashlib.sha256(_LOGIN_STYLE.encode("utf-8")).digest()).decode("ascii")


def build_login_route(provider: Any, password: str, origin: str) -> Route:
    """Create a short-lived password and consent page for pending OAuth requests."""
    if not password:
        raise ValueError("The MCP login password must not be empty.")

    parsed_origin = urlsplit(origin)
    if (
        parsed_origin.scheme.lower() not in {"https", "http"}
        or not parsed_origin.netloc
        or parsed_origin.path not in {"", "/"}
        or parsed_origin.query
        or parsed_origin.fragment
        or parsed_origin.username is not None
        or parsed_origin.password is not None
    ):
        raise ValueError("The login origin must be an HTTP or HTTPS origin.")
    expected_origin = f"{parsed_origin.scheme.lower()}://{parsed_origin.netloc.lower()}"

    csrf_secret = secrets.token_bytes(32)
    failed_attempts: OrderedDict[str, deque[float]] = OrderedDict()

    def secure_response(response: Response, redirect_origin: str | None = None) -> Response:
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            f"default-src 'none'; style-src 'sha256-{_STYLE_HASH}'; "
            f"form-action 'self'{f' {redirect_origin}' if redirect_origin else ''}; "
            "base-uri 'none'; frame-ancestors 'none'"
        )
        return response

    def csrf_value(handle: str, nonce: str) -> str:
        message = f"{handle}\0{nonce}".encode("utf-8")
        return hmac.new(csrf_secret, message, hashlib.sha256).hexdigest()

    def secure_text_equal(first: str, second: str) -> bool:
        try:
            return hmac.compare_digest(first.encode("utf-8"), second.encode("utf-8"))
        except UnicodeEncodeError:
            return False

    def callback_origin(pending: Any) -> str:
        target = urlsplit(str(pending.redirect_uri))
        scheme = target.scheme.lower()
        hostname = target.hostname
        if scheme not in {"http", "https"} or not hostname:
            raise ValueError("The approved OAuth redirect URI has no supported HTTP origin.")
        if target.username is not None or target.password is not None:
            raise ValueError("The approved OAuth redirect URI must not include credentials.")
        if scheme == "http" and hostname.lower() not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("The approved OAuth redirect URI must use HTTPS.")
        try:
            port = target.port
        except ValueError as error:
            raise ValueError("The approved OAuth redirect URI has an invalid port.") from error
        hostname = hostname.lower()
        if ":" in hostname:
            hostname = f"[{hostname}]"
        default_port = 443 if scheme == "https" else 80
        authority = hostname if port in {None, default_port} else f"{hostname}:{port}"
        return f"{scheme}://{authority}"

    def take_attempt_slot(source: str, now: float) -> tuple[bool, int]:
        for key, attempts in list(failed_attempts.items()):
            while attempts and now - attempts[0] >= _ATTEMPT_WINDOW_SECONDS:
                attempts.popleft()
            if not attempts:
                failed_attempts.pop(key, None)

        attempts = failed_attempts.get(source)
        if attempts is not None:
            failed_attempts.move_to_end(source)
            if len(attempts) >= _MAX_FAILED_ATTEMPTS:
                wait = _ATTEMPT_WINDOW_SECONDS - (now - attempts[0])
                return False, max(1, ceil(wait))
        return True, 0

    def record_failed_attempt(source: str, now: float) -> None:
        attempts = failed_attempts.setdefault(source, deque())
        attempts.append(now)
        failed_attempts.move_to_end(source)
        while len(failed_attempts) > _MAX_RATE_LIMIT_SOURCES:
            failed_attempts.popitem(last=False)

    def client_source(request: Request) -> str:
        if request.client is not None and request.client.host:
            return request.client.host
        return "unknown"

    def render_login(
        handle: str,
        pending: Any,
        csrf_nonce: str,
        *,
        error: str | None = None,
        status_code: int = 200,
    ) -> Response:
        scopes = pending.scopes or []
        scope_items = []
        for scope in scopes:
            description = _KNOWN_SCOPES.get(scope, f"Read access for scope {scope}.")
            scope_items.append(f"<li>{html.escape(description)}</li>")
        consent = "<ul>" + "".join(scope_items) + "</ul>" if scope_items else "<p>No specific read permissions were requested.</p>"
        error_message = (
            f'<p role="alert">{html.escape(error)}</p>' if error else ""
        )
        token = csrf_value(handle, csrf_nonce)
        document = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Authorize Moodle and WebUntis</title>
  <style>{_LOGIN_STYLE}</style>
</head>
<body>
  <main>
    <h1>Sign in to Moodle and WebUntis MCP</h1>
    <p>ChatGPT is requesting permission to read:</p>
    {consent}
    {error_message}
    <form method="post" action="/login">
      <input type="hidden" name="request" value="{html.escape(handle, quote=True)}">
      <input type="hidden" name="csrf" value="{html.escape(token, quote=True)}">
      <label for="password">Dedicated MCP password</label>
      <input id="password" name="password" type="password" autocomplete="current-password"
        maxlength="{_MAX_PASSWORD_BYTES}" required autofocus>
      <button type="submit">Authorize and continue to ChatGPT</button>
    </form>
  </main>
</body>
</html>"""
        response = secure_response(
            HTMLResponse(document, status_code=status_code),
            redirect_origin=callback_origin(pending),
        )
        response.set_cookie(
            _CSRF_COOKIE,
            csrf_nonce,
            max_age=600,
            path="/",
            secure=True,
            httponly=True,
            samesite="lax",
        )
        return response

    async def get_pending(handle: str) -> Any | None:
        try:
            return provider.get_pending(handle)
        except Exception:
            logger.exception("Could not look up a pending OAuth authorization.")
            return None

    async def login(request: Request) -> Response:
        if request.method == "GET":
            handles = request.query_params.getlist("request")
            if len(handles) != 1 or not handles[0]:
                return secure_response(HTMLResponse("Invalid or expired sign-in request.", status_code=400))
            handle = handles[0]
            pending = await get_pending(handle)
            if pending is None:
                return secure_response(HTMLResponse("Invalid or expired sign-in request.", status_code=400))
            cookie_nonce = request.cookies.get(_CSRF_COOKIE, "")
            if not re.fullmatch(r"[A-Za-z0-9_-]{43}", cookie_nonce):
                cookie_nonce = secrets.token_urlsafe(32)
            return render_login(handle, pending, cookie_nonce)

        if request.headers.get("origin", "").rstrip("/").lower() != expected_origin:
            return secure_response(HTMLResponse("Request origin was not accepted.", status_code=403))

        content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type != "application/x-www-form-urlencoded":
            return secure_response(HTMLResponse("Expected a sign-in form.", status_code=415))

        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > _MAX_FORM_BYTES:
                    return secure_response(HTMLResponse("Sign-in form is too large.", status_code=413))
            except ValueError:
                return secure_response(HTMLResponse("Invalid sign-in form.", status_code=400))

        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > _MAX_FORM_BYTES:
                return secure_response(HTMLResponse("Sign-in form is too large.", status_code=413))
            body.extend(chunk)
        try:
            form = parse_qs(body.decode("utf-8"), keep_blank_values=True, max_num_fields=8)
        except (UnicodeDecodeError, ValueError):
            return secure_response(HTMLResponse("Invalid sign-in form.", status_code=400))

        def one_value(key: str) -> str | None:
            values = form.get(key, [])
            return values[0] if len(values) == 1 else None

        handle = one_value("request")
        posted_csrf = one_value("csrf")
        submitted_password = one_value("password")
        cookie_nonce = request.cookies.get(_CSRF_COOKIE)
        if not handle or not posted_csrf or not submitted_password or not cookie_nonce:
            return secure_response(HTMLResponse("Sign-in request was not accepted.", status_code=400))

        pending = await get_pending(handle)
        if pending is None:
            return secure_response(HTMLResponse("Invalid or expired sign-in request.", status_code=400))

        expected_csrf = csrf_value(handle, cookie_nonce)
        if not secure_text_equal(posted_csrf, expected_csrf):
            return secure_response(HTMLResponse("Sign-in request was not accepted.", status_code=403))

        try:
            submitted_bytes = submitted_password.encode("utf-8")
            expected_password = password.encode("utf-8")
        except UnicodeEncodeError:
            submitted_bytes = b""
            expected_password = password.encode("utf-8")
        if len(submitted_bytes) > _MAX_PASSWORD_BYTES:
            return secure_response(HTMLResponse("Sign-in form is too large.", status_code=413))

        source = client_source(request)
        now = time.monotonic()
        allowed, retry_after = take_attempt_slot(source, now)
        if not allowed:
            response = secure_response(HTMLResponse("Too many attempts. Try again later.", status_code=429))
            response.headers["Retry-After"] = str(retry_after)
            return response

        if not hmac.compare_digest(submitted_bytes, expected_password):
            record_failed_attempt(source, now)
            return render_login(
                handle,
                pending,
                cookie_nonce,
                error="The password was not accepted.",
                status_code=401,
            )

        try:
            callback_url = provider.approve(handle)
        except Exception:
            logger.exception("Could not approve a pending OAuth authorization.")
            callback_url = None
        if not callback_url:
            return secure_response(HTMLResponse("Invalid or expired sign-in request.", status_code=400))

        failed_attempts.pop(source, None)
        return secure_response(RedirectResponse(callback_url, status_code=303))

    return Route("/login", endpoint=login, methods=["GET", "POST"], name="oauth_login")
