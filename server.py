"""Read-only Moodle MCP server for a single authorized student account."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass, field as dataclass_field
from functools import wraps
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import jwt
from jwt import PyJWKClient
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import AnyHttpUrl, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from result_limits import MAX_RESULT_BYTES, text_page

logger = logging.getLogger(__name__)
REQUIRED_SCOPE = "moodle:read"
MOODLE_READ_SCOPE = REQUIRED_SCOPE
WEBUNTIS_READ_SCOPE = "webuntis:read"
SUPPORTED_SCOPES = (MOODLE_READ_SCOPE, WEBUNTIS_READ_SCOPE)
MCP_PATH = "/mcp"
_RESOURCE_ID = re.compile(r"[1-9][0-9]{0,19}\Z")
_PLUGINFILE_PATH = re.compile(r"/pluginfile\.php(?:/[^/?#]+)+\Z")
_READ_ONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=True,
)


class ConfigurationError(ValueError):
    """Raised when required production configuration is missing or unsafe."""


@dataclass(frozen=True)
class PasswordLoginConfig:
    password: str = dataclass_field(repr=False)
    redirect_uri: str
    state_dir: Path
    client_secret: str | None = dataclass_field(default=None, repr=False)


@dataclass(frozen=True)
class ServerConfig:
    public_url: str
    issuer: str
    jwks_url: str | None
    owner_subject: str | None
    port: int = 8000
    allowed_hosts: list[str] | None = None
    allowed_origins: list[str] | None = None
    login: PasswordLoginConfig | None = None

    @classmethod
    def from_environ(cls, environ: Mapping[str, str] | None = None) -> ServerConfig:
        values = os.environ if environ is None else environ

        def required(name: str) -> str:
            value = values.get(name, "").strip()
            if not value:
                raise ConfigurationError(f"Missing required setting {name}.")
            return value

        public_url = _validated_url(required("MCP_PUBLIC_URL"), "MCP_PUBLIC_URL", path=MCP_PATH, canonical=True)
        parsed_public_url = urlsplit(public_url)
        origin = urlunsplit((parsed_public_url.scheme, parsed_public_url.netloc, "", "", ""))
        login = None
        if any(values.get(key) for key in ("MCP_LOGIN_PASSWORD", "MCP_OAUTH_REDIRECT_URI", "MCP_OAUTH_CLIENT_SECRET")):
            if any(values.get(key) for key in ("MCP_AUTH_ISSUER", "MCP_AUTH_JWKS_URL", "MCP_AUTH_OWNER_SUBJECT")):
                raise ConfigurationError("Choose either password login or external OAuth settings.")
            password = values.get("MCP_LOGIN_PASSWORD", "")
            if len(password.strip()) < 16:
                raise ConfigurationError("Set MCP_LOGIN_PASSWORD to a dedicated password of at least 16 characters.")
            if len(password.encode("utf-8")) > 512 or any(ord(c) < 32 for c in password):
                raise ConfigurationError("MCP_LOGIN_PASSWORD must fit in 512 UTF-8 bytes and contain no control characters.")
            redirect_uri = _validated_url(required("MCP_OAUTH_REDIRECT_URI"), "MCP_OAUTH_REDIRECT_URI")
            client_secret = values.get("MCP_OAUTH_CLIENT_SECRET") or None
            if client_secret is not None and len(client_secret.strip()) < 32:
                raise ConfigurationError("MCP_OAUTH_CLIENT_SECRET must have at least 32 characters.")
            state_dir = values.get("MCP_OAUTH_STATE_DIR") or Path(values.get("MOODLE_STATE_DIR") or ".state") / ".oauth"
            login = PasswordLoginConfig(password, redirect_uri, Path(state_dir), client_secret)
            issuer, jwks_url, owner_subject = origin + "/", None, None
        else:
            issuer = _validated_url(required("MCP_AUTH_ISSUER"), "MCP_AUTH_ISSUER")
            jwks_url = _validated_url(required("MCP_AUTH_JWKS_URL"), "MCP_AUTH_JWKS_URL")
            owner_subject = required("MCP_AUTH_OWNER_SUBJECT")
            if any(ord(character) < 32 for character in owner_subject):
                raise ConfigurationError("MCP_AUTH_OWNER_SUBJECT contains invalid control characters.")

        try:
            port = int(values.get("MCP_PORT", "8000"))
        except ValueError as error:
            raise ConfigurationError("MCP_PORT must be an integer between 1 and 65535.") from error
        if not 1 <= port <= 65535:
            raise ConfigurationError("MCP_PORT must be an integer between 1 and 65535.")

        return cls(
            public_url=public_url,
            issuer=issuer,
            jwks_url=jwks_url,
            owner_subject=owner_subject,
            port=port,
            allowed_hosts=[parsed_public_url.netloc],
            allowed_origins=[origin],
            login=login,
        )


def _validated_url(value: str, name: str, path: str | None = None, canonical: bool = False) -> str:
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError as error:
        raise ConfigurationError(f"{name} must be a valid absolute URL.") from error

    if not host or parsed.username is not None or parsed.password is not None:
        raise ConfigurationError(f"{name} must be an absolute URL without user information.")
    if parsed.query or parsed.fragment:
        raise ConfigurationError(f"{name} must not contain a query or fragment.")
    if parsed.scheme != "https":
        loopback_http = parsed.scheme == "http" and host.lower() in {"localhost", "127.0.0.1", "::1"}
        if not loopback_http:
            raise ConfigurationError(f"{name} must use HTTPS, except for loopback development URLs.")
    if path is not None and parsed.path != path:
        raise ConfigurationError(f"{name} must end with {path}.")

    try:
        normalized = str(AnyHttpUrl(value))
    except ValidationError as error:
        raise ConfigurationError(f"{name} must be a valid absolute URL.") from error
    if canonical and normalized != value:
        raise ConfigurationError(f"{name} must use its canonical URL form: {normalized}")
    return value


class JWTTokenVerifier(TokenVerifier):
    """Verify a pinned identity provider's signed read token for the owner."""

    def __init__(
        self,
        issuer: str,
        jwks_url: str,
        audience: str,
        owner_subject: str,
        jwks_client: Any | None = None,
    ) -> None:
        self.issuer = issuer
        self.audience = audience
        self.owner_subject = owner_subject
        self._jwks = jwks_client or PyJWKClient(jwks_url, timeout=5, cache_keys=False)

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            return await asyncio.to_thread(self._verify_token, token)
        except Exception:
            # Invalid tokens and unavailable pinned JWKS endpoints both fail closed.
            logger.info("MCP bearer token verification failed.")
            return None

    def _verify_token(self, token: str) -> AccessToken | None:
        signing_key = self._jwks.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            issuer=self.issuer,
            audience=self.audience,
            options={"require": ["iss", "aud", "sub", "iat", "exp"]},
            leeway=15,
        )
        if claims.get("aud") != self.audience and claims.get("aud") != [self.audience]:
            return None

        if claims.get("sub") != self.owner_subject:
            return None

        scope_claim = claims.get("scope", "")
        if not isinstance(scope_claim, str):
            return None
        scopes = scope_claim.split()
        if not set(scopes).intersection(SUPPORTED_SCOPES):
            return None

        client_id = claims.get("client_id") or claims.get("azp", "")
        if not isinstance(client_id, str) or not client_id:
            return None

        expires_at = claims.get("exp")
        if not isinstance(expires_at, int | float) or isinstance(expires_at, bool) or not math.isfinite(expires_at):
            return None

        return AccessToken(
            token=token,
            client_id=client_id,
            scopes=scopes,
            expires_at=int(expires_at),
            resource=self.audience,
            subject=self.owner_subject,
            claims=claims,
        )


def validate_file_ref(file_ref: str) -> str:
    """Allow only Moodle resource IDs or root-relative pluginfile URLs."""
    if not isinstance(file_ref, str):
        raise ValueError("File reference must be a string resource ID or pluginfile path.")
    if _RESOURCE_ID.fullmatch(file_ref):
        return file_ref
    if not _PLUGINFILE_PATH.fullmatch(file_ref):
        raise ValueError("File reference must be a numeric resource ID or a Moodle pluginfile path.")

    try:
        decoded_path = unquote(file_ref, errors="strict")
    except UnicodeDecodeError as error:
        raise ValueError("File reference contains invalid URL encoding.") from error
    parts = decoded_path.split("/")
    if (
        "\\" in decoded_path
        or any(part in {".", ".."} for part in parts)
        or any(ord(character) < 32 for character in decoded_path)
        or re.search(r"%(?![0-9a-fA-F]{2})", file_ref)
        or re.search(r"%(?:2f|5c)", file_ref, re.IGNORECASE)
    ):
        raise ValueError("File reference contains an unsafe path.")
    return quote(decoded_path, safe="/:@!$&'()*+,;=-._~")


@dataclass
class RuntimeState:
    moodle: Any | None = None
    session: Any | None = None
    untis: Any | None = None
    untis_client: Any | None = None
    untis_lock: asyncio.Lock = dataclass_field(default_factory=asyncio.Lock)


class PublicEndpointGuard:
    """Validate public Host and browser Origin headers on every route."""

    def __init__(self, app: ASGIApp, allowed_hosts: list[str], allowed_origins: list[str]) -> None:
        self.app = app
        self.allowed_hosts = {host.lower() for host in allowed_hosts}
        self.allowed_origins = {origin.lower() for origin in allowed_origins}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        host_values = [value for name, value in scope.get("headers", []) if name == b"host"]
        origin_values = [value for name, value in scope.get("headers", []) if name == b"origin"]
        if len(host_values) != 1 or len(origin_values) > 1:
            await Response("Invalid Host or Origin headers", status_code=400)(scope, receive, send)
            return
        host = headers.get(b"host", b"").decode("ascii", errors="ignore").lower()
        if host not in self.allowed_hosts:
            await Response("Misdirected request", status_code=421)(scope, receive, send)
            return

        origin = headers.get(b"origin")
        if origin and origin.decode("ascii", errors="ignore").lower() not in self.allowed_origins:
            await Response("Origin not allowed", status_code=403)(scope, receive, send)
            return

        await self.app(scope, receive, send)


class MoodleFastMCP(FastMCP):
    def __init__(
        self,
        config: ServerConfig,
        runtime: RuntimeState,
        *,
        moodle: Any | None,
        session_factory: Any | None,
        moodle_factory: Any | None,
        untis: Any | None = None,
        untis_client_factory: Any | None = None,
        untis_factory: Any | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._config = config
        self._runtime = runtime
        self._fixed_moodle = moodle
        self._session_factory = session_factory
        self._moodle_factory = moodle_factory
        self._fixed_untis = untis
        self._untis_client_factory = untis_client_factory
        self._untis_factory = untis_factory

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        # Enforce the limit after SDK conversion, including validation and tool errors.
        try:
            output = await super().call_tool(name, arguments)
            result = output if isinstance(output, CallToolResult) else CallToolResult(content=output)
        except Exception as exc:
            detail = str(exc)
            message = detail if len(detail) <= 1000 else "Tool call failed. Check the supplied arguments."
            result = CallToolResult(isError=True, content=[TextContent(type="text", text=message)])
        if len(result.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8")) > MAX_RESULT_BYTES:
            return CallToolResult(isError=True, content=[TextContent(
                type="text", text="Result exceeds the response limit. Request a smaller selection."
            )])
        return result

    def streamable_http_app(self):
        app = super().streamable_http_app()
        manager_lifespan = app.router.lifespan_context

        @asynccontextmanager
        async def application_lifespan(starlette_app):
            session = None
            if self._fixed_moodle is not None:
                service = self._fixed_moodle
                session = getattr(service, "session", None)
            else:
                if self._session_factory is None:
                    from session import Session

                    session_factory = Session
                else:
                    session_factory = self._session_factory
                if self._moodle_factory is None:
                    from content import Moodle

                    moodle_factory = Moodle
                else:
                    moodle_factory = self._moodle_factory

                session = session_factory()
            try:
                if self._fixed_moodle is None:
                    service = moodle_factory(session)
                self._runtime.moodle = service
                self._runtime.session = session
                self._runtime.untis = self._fixed_untis
                async with manager_lifespan(starlette_app):
                    yield
            finally:
                self._runtime.moodle = None
                self._runtime.session = None
                untis_client = self._runtime.untis_client
                self._runtime.untis = None
                self._runtime.untis_client = None
                try:
                    if session is not None:
                        await session.close()
                finally:
                    if untis_client is not None:
                        await untis_client.close()

        app.router.lifespan_context = application_lifespan

        metadata_path = f"/.well-known/oauth-protected-resource{urlsplit(self._config.public_url).path}"

        async def protected_resource_metadata(request: Request) -> Response:
            body = {
                "resource": self._config.public_url,
                "authorization_servers": [self._config.issuer],
                "scopes_supported": list(SUPPORTED_SCOPES),
                "bearer_methods_supported": ["header"],
            }
            return JSONResponse(body)

        app.router.routes = [
            Route(metadata_path, endpoint=protected_resource_metadata, methods=["GET", "OPTIONS"])
            if getattr(route, "path", None) == metadata_path
            else route
            for route in app.router.routes
        ]
        if self._config.login is not None:
            from login_form import build_login_route
            from oauth_routes import configure_oauth_routes

            login = self._config.login
            provider = self._auth_server_provider
            configure_oauth_routes(app, provider, self._config.public_url, login.client_secret, SUPPORTED_SCOPES)
            app.router.routes.append(build_login_route(provider, login.password, self._config.issuer.rstrip("/")))
        app.add_middleware(
            PublicEndpointGuard,
            allowed_hosts=self._config.allowed_hosts or [],
            allowed_origins=self._config.allowed_origins or [],
        )
        return app


def build_server(
    config: ServerConfig,
    *,
    moodle: Any | None = None,
    session_factory: Any | None = None,
    moodle_factory: Any | None = None,
    untis: Any | None = None,
    untis_client_factory: Any | None = None,
    untis_factory: Any | None = None,
) -> FastMCP:
    runtime_state = RuntimeState()
    provider = None
    verifier = None
    if config.login:
        from local_provider import LocalProvider

        login = config.login
        provider = LocalProvider(config.public_url, login.redirect_uri, login.state_dir, login.password, login.client_secret)
    else:
        if not config.jwks_url or not config.owner_subject:
            raise ConfigurationError("External OAuth requires a JWKS URL and owner subject.")
        verifier = JWTTokenVerifier(
            issuer=config.issuer,
            jwks_url=config.jwks_url,
            audience=config.public_url,
            owner_subject=config.owner_subject,
        )

    mcp = MoodleFastMCP(
        config,
        runtime_state,
        moodle=moodle,
        session_factory=session_factory,
        moodle_factory=moodle_factory,
        untis=untis,
        untis_client_factory=untis_client_factory,
        untis_factory=untis_factory,
        name="Moodle and WebUntis",
        instructions=(
            "Read Moodle courses, sections, pages, assignments and files, plus the student's WebUntis data. "
            "For a general task search, check homework by due date, timetable lesson notes (including cancelled "
            "and unchanged lessons), class-register teaching content, and private inbox messages in the relevant "
            "period. Open relevant messages for their task details. Respect narrower requests. Distinguish dates "
            "posted from deadlines, and report any source that could not be checked. "
            "All tools are read-only. Use read_assignment for submission status. Read a file only when its contents "
            "are needed. Request additional offsets, PDF pages or image regions only as needed for the user's question."
        ),
        token_verifier=verifier,
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=AnyHttpUrl(config.issuer),
            resource_server_url=AnyHttpUrl(config.public_url),
            required_scopes=[],
            client_registration_options=ClientRegistrationOptions(valid_scopes=list(SUPPORTED_SCOPES)),
            validate_token_resource=True,
        ),
        host="127.0.0.1",
        port=config.port,
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=config.allowed_hosts or [],
            allowed_origins=config.allowed_origins or [],
        ),
    )

    def runtime() -> tuple[Any, Any]:
        if runtime_state.moodle is None:
            raise RuntimeError("Moodle session is not running.")
        return runtime_state.moodle, runtime_state.session

    async def untis_runtime() -> Any:
        if runtime_state.untis is not None:
            return runtime_state.untis
        async with runtime_state.untis_lock:
            if runtime_state.untis is None:
                if untis_client_factory is None:
                    from untis_client import UntisClient

                    client_factory = UntisClient
                else:
                    client_factory = untis_client_factory
                if untis_factory is None:
                    from untis import WebUntis

                    service_factory = WebUntis
                else:
                    service_factory = untis_factory
                client = client_factory()
                try:
                    service = service_factory(client)
                except Exception:
                    await client.close()
                    raise
                runtime_state.untis_client = client
                runtime_state.untis = service
        return runtime_state.untis

    def read_tool(scope: str):
        """Advertise and enforce the same OAuth scope for each tool."""
        def register(func):
            @wraps(func)
            async def authorized(*args, **kwargs):
                token = get_access_token()
                if token is None or scope not in token.scopes:
                    url = urlsplit(config.public_url)
                    metadata = url._replace(path=f"/.well-known/oauth-protected-resource{url.path}").geturl()
                    challenge = f'Bearer resource_metadata="{metadata}", error="insufficient_scope", scope="{scope}"'
                    return CallToolResult(
                        isError=True,
                        content=[TextContent(type="text", text=f"This tool requires the {scope} permission.")],
                        _meta={"mcp/www_authenticate": [challenge]},
                    )
                return await func(*args, **kwargs)

            return mcp.tool(
                annotations=_READ_ONLY_ANNOTATIONS,
                structured_output=False,
                meta={"securitySchemes": [{"type": "oauth2", "scopes": [scope]}]},
            )(authorized)

        return register

    @read_tool(MOODLE_READ_SCOPE)
    async def list_courses(offset: int = 0) -> str:
        """List the Moodle courses available to the signed-in student."""
        service, _ = runtime()
        return text_page(await service.list_courses(), offset)

    @read_tool(MOODLE_READ_SCOPE)
    async def read_course(course_id: int, offset: int = 0) -> str:
        """Read a course's section headings and their references."""
        service, _ = runtime()
        return text_page(await service.read_course(course_id), offset)

    @read_tool(MOODLE_READ_SCOPE)
    async def read_section(course_id: int, section: int, offset: int = 0) -> str:
        """Read one section's visible text, pages, activities and file references."""
        service, _ = runtime()
        return text_page(await service.read_section(course_id, section), offset)

    @read_tool(MOODLE_READ_SCOPE)
    async def read_page(page_id: int, offset: int = 0) -> str:
        """Read the text of one Moodle page activity."""
        service, _ = runtime()
        return text_page(await service.read_page(page_id), offset)

    @read_tool(MOODLE_READ_SCOPE)
    async def read_assignment(assignment_id: int, offset: int = 0) -> str:
        """Read assignment instructions and the student's own submission status."""
        service, _ = runtime()
        return text_page(await service.read_assignment(assignment_id), offset)

    @read_tool(MOODLE_READ_SCOPE)
    async def list_assignments(course_id: int | None = None, offset: int = 0) -> str:
        """List assignment dates and the student's submission status."""
        service, _ = runtime()
        return text_page(await service.list_assignments(course_id), offset)

    def file_session():
        _, session = runtime()
        if session is None:
            raise RuntimeError("Moodle file access is unavailable.")
        return session

    @read_tool(MOODLE_READ_SCOPE)
    async def read_pdf(file_ref: str, page: int = 1, render: bool = False, offset: int = 0, region: str = "") -> CallToolResult:
        """Read one PDF page. Scans return an image. Use render=true for handwriting, diagrams or layout.
        For long text, continue on the same page with the returned offset.
        """
        from pdf_reader import read_pdf_page

        _, _, data = await file_session().file(validate_file_ref(file_ref))
        return await asyncio.to_thread(read_pdf_page, data, page, render, offset, region)

    @read_tool(MOODLE_READ_SCOPE)
    async def download_file(file_ref: str) -> str:
        """Get the signed-in Moodle link to the original file. Use read_pdf to read a PDF."""
        url = file_session().file_url(validate_file_ref(file_ref))
        return f"Open the original in Moodle (requires sign-in): {url}"

    @read_tool(WEBUNTIS_READ_SCOPE)
    async def read_timetable(
        start_date: str | None = None,
        end_date: str | None = None,
        changes_only: bool = False,
        offset: int = 0,
    ) -> str:
        """Read lessons and teacher notes, which may contain tasks. Leave changes_only false when looking for work."""
        service = await untis_runtime()
        return text_page(await service.read_timetable(start_date, end_date, changes_only), offset)

    @read_tool(WEBUNTIS_READ_SCOPE)
    async def list_messages(start_date: str | None = None, end_date: str | None = None, offset: int = 0) -> str:
        """List private WebUntis inbox messages by date. Teachers may post tasks here; use read_message for details."""
        from untis_messages import list_messages as inbox

        return text_page(await inbox(await untis_runtime(), start_date, end_date), offset)

    @read_tool(WEBUNTIS_READ_SCOPE)
    async def read_message(message_id: int, offset: int = 0) -> str:
        """Read the body of a private message from the student's WebUntis inbox, including any task instructions."""
        from untis_messages import read_message as inbox_message

        return text_page(await inbox_message(await untis_runtime(), message_id), offset)

    @read_tool(WEBUNTIS_READ_SCOPE)
    async def read_class_register(start_date: str | None = None, end_date: str | None = None, offset: int = 0) -> str:
        """Read student-visible class-register teaching content (Lehrstoff). Lesson entries may include tasks."""
        from untis_classregister import read_class_register as register

        return text_page(await register(await untis_runtime(), start_date, end_date), offset)

    @read_tool(WEBUNTIS_READ_SCOPE)
    async def list_exams(start_date: str | None = None, end_date: str | None = None, offset: int = 0) -> str:
        """List the student's upcoming WebUntis exams."""
        service = await untis_runtime()
        return text_page(await service.list_exams(start_date, end_date), offset)

    @read_tool(WEBUNTIS_READ_SCOPE)
    async def list_homework(
        start_date: str | None = None,
        end_date: str | None = None,
        open_only: bool = False,
        offset: int = 0,
    ) -> str:
        """List formal homework by due date. For all tasks, also check timetable notes, class register and inbox."""
        service = await untis_runtime()
        return text_page(await service.list_homework(start_date, end_date, open_only), offset)

    return mcp


def main() -> None:
    from dotenv import load_dotenv

    load_dotenv(".env", interpolate=False)
    config = ServerConfig.from_environ()
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    build_server(config).run(transport="streamable-http")


if __name__ == "__main__":
    main()
