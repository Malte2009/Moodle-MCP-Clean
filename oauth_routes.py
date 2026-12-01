"""Compatibility and validation around the SDK's OAuth HTTP handlers."""

from __future__ import annotations

import base64
import binascii
import re
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlsplit, urlunsplit

from mcp.server.auth.routes import cors_middleware
from mcp.server.transport_security import RequestBodyLimitMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route


_OAUTH_BODY_LIMIT = 16 * 1024
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}\Z")
_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}\Z")


def _error(description: str, code: str = "invalid_request", status: int = 400):
    return JSONResponse(
        {"error": code, "error_description": description},
        status_code=status,
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


class _ValidatedOAuthEndpoint:
    def __init__(self, app, provider, public_url: str, client_secret: str | None, path: str):
        self.app = app
        self.provider = provider
        self.public_url = public_url
        self.client_secret = client_secret
        self.path = path

    async def __call__(self, scope, receive, send):
        request = Request(scope, receive)
        if request.method == "OPTIONS":
            return await self.app(scope, receive, send)
        if request.method == "GET":
            raw = scope.get("query_string", b"")
        else:
            if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/x-www-form-urlencoded":
                return await _error("Use application/x-www-form-urlencoded.")(scope, receive, send)
            raw = await request.body()

        try:
            if len(raw) > _OAUTH_BODY_LIMIT:
                return await _error("Request parameters are too large.", status=413)(scope, receive, send)
            pairs = parse_qsl(raw.decode("utf-8"), keep_blank_values=True, errors="strict", max_num_fields=40)
            params = dict(pairs)
            if len(params) != len(pairs):
                raise ValueError("Duplicate parameters")
        except (ValueError, UnicodeError):
            return await _error("Malformed or duplicate OAuth parameters.")(scope, receive, send)

        if "resource" in params and params["resource"] != self.public_url:
            return await _error("The resource must match this MCP server.")(scope, receive, send)

        if self.path == "/authorize":
            client = await self.provider.get_client(params.get("client_id", ""))
            if "redirect_uri" in params and client is not None:
                registered = [str(uri) for uri in client.redirect_uris or []]
                if params["redirect_uri"] not in registered:
                    return await _error("The redirect URI must exactly match the registered callback.")(scope, receive, send)
            if params.get("code_challenge_method") != "S256" or not _CHALLENGE.fullmatch(params.get("code_challenge", "")):
                return await _error("A valid S256 PKCE code challenge is required.")(scope, receive, send)

            original_send = send

            async def send_authorization_response(message):
                if message["type"] == "http.response.start" and client is not None:
                    headers = []
                    for name, value in message.get("headers", []):
                        if name.lower() == b"location":
                            location = urlsplit(value.decode("latin-1"))
                            callbacks = [urlsplit(str(uri)) for uri in client.redirect_uris or []]
                            is_callback = any(
                                (location.scheme, location.netloc, location.path) == (uri.scheme, uri.netloc, uri.path)
                                for uri in callbacks
                            )
                            query = parse_qsl(location.query, keep_blank_values=True)
                            if is_callback and any(key == "error" for key, _ in query):
                                origin = urlsplit(self.public_url)
                                issuer = urlunsplit((origin.scheme, origin.netloc, "/", "", ""))
                                query = [(key, item) for key, item in query if key != "iss"]
                                query.append(("iss", issuer))
                                value = location._replace(query=urlencode(query)).geturl().encode("latin-1")
                        headers.append((name, value))
                    message = {**message, "headers": headers}
                await original_send(message)

            send = send_authorization_response
        else:
            authentication = request.headers.get("authorization")
            if authentication is not None:
                if not self.client_secret or "client_secret" in params:
                    return await _error("Use one registered client authentication method.", "invalid_client", 401)(scope, receive, send)
                try:
                    scheme, encoded = authentication.split(" ", 1)
                    if scheme.lower() != "basic":
                        raise ValueError("Invalid scheme")
                    credentials = base64.b64decode(encoded, validate=True).decode("utf-8")
                    client_id, secret = credentials.split(":", 1)
                    client_id, secret = unquote_plus(client_id), unquote_plus(secret)
                    if "client_id" in params and params["client_id"] != client_id:
                        raise ValueError("Conflicting client IDs")
                except (ValueError, UnicodeError, binascii.Error):
                    return await _error("Invalid Basic client authentication.", "invalid_client", 401)(scope, receive, send)
                params.update(client_id=client_id, client_secret=secret)
            elif not self.client_secret and "client_secret" in params:
                return await _error("This client uses public client authentication.", "invalid_client", 401)(scope, receive, send)

            if params.get("grant_type") == "authorization_code" and not _VERIFIER.fullmatch(params.get("code_verifier", "")):
                return await _error("A valid PKCE code verifier is required.")(scope, receive, send)

        # The SDK expects a body client_id even for HTTP Basic. Replay a normalized
        # form so its client authenticator validates both registered secret methods.
        if request.method == "POST":
            body = urlencode(params).encode("utf-8")
            scope = dict(scope)
            scope["headers"] = [
                (name, value) for name, value in scope["headers"]
                if name.lower() not in {b"content-length", b"authorization"}
            ] + [(b"content-length", str(len(body)).encode("ascii"))]
            original_receive = receive
            body_sent = False

            async def replay():
                nonlocal body_sent
                if body_sent:
                    return await original_receive()
                body_sent = True
                return {"type": "http.request", "body": body, "more_body": False}

            receive = replay
        return await self.app(scope, receive, send)


def configure_oauth_routes(app, provider, public_url: str, client_secret: str | None, scopes):
    """Keep SDK endpoints and advertise the configured static client's methods."""
    parsed = urlsplit(public_url)
    issuer = urlunsplit((parsed.scheme, parsed.netloc, "/", "", ""))

    async def metadata(request):
        origin = issuer.rstrip("/")
        return JSONResponse(
            {
                "issuer": issuer,
                "authorization_endpoint": f"{origin}/authorize",
                "token_endpoint": f"{origin}/token",
                "scopes_supported": list(scopes),
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "authorization_response_iss_parameter_supported": True,
                "token_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic"] if client_secret else ["none"],
            },
            headers={"Cache-Control": "no-store"},
        )

    routes = []
    for route in app.router.routes:
        if getattr(route, "path", None) == "/.well-known/oauth-authorization-server":
            route = Route(route.path, cors_middleware(metadata, ["GET", "OPTIONS"]), methods=["GET", "OPTIONS"])
        elif getattr(route, "path", None) in {"/authorize", "/token"}:
            endpoint = _ValidatedOAuthEndpoint(route.app, provider, public_url, client_secret, route.path)
            route = Route(route.path, RequestBodyLimitMiddleware(endpoint, _OAUTH_BODY_LIMIT), methods=route.methods)
        routes.append(route)
    app.router.routes = routes
