"""Single-owner OAuth authorization server backed by a small SQLite database."""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl


CLIENT_ID = "chatgpt"
OWNER_SUBJECT = "owner"
SUPPORTED_SCOPES = ("moodle:read", "webuntis:read")
AUTHORIZATION_CODE_TTL = 300
ACCESS_TOKEN_TTL = 900
REFRESH_TOKEN_TTL = 60 * 60 * 24 * 30
MAX_PENDING_AUTHORIZATIONS = 64


class _ClosingConnection(sqlite3.Connection):
    """Close the SQLite handle after its transaction context finishes."""

    def __exit__(self, exception_type, exception, traceback):
        try:
            return super().__exit__(exception_type, exception, traceback)
        finally:
            self.close()


class LocalProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    """Issue opaque, resource-bound OAuth tokens after the owner approves login."""

    def __init__(
        self,
        public_url: str,
        redirect_uri: str,
        state_dir: str | Path,
        password: str,
        client_secret: str | None = None,
    ) -> None:
        if not password:
            raise ValueError("The OAuth password must not be empty.")

        self.public_url = public_url
        self.redirect_uri = str(AnyUrl(redirect_uri))
        self.client_secret = client_secret or None
        self.client_auth_method = "client_secret_post" if self.client_secret else "none"
        public = urlsplit(public_url)
        self.login_url = urlunsplit((public.scheme, public.netloc, "/login", "", ""))
        self.issuer = urlunsplit((public.scheme, public.netloc, "/", "", ""))

        self.state_path = Path(state_dir)
        self.state_path.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.database_path = self.state_path / "oauth.sqlite3"
        self._initialize(password)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=10, factory=_ClosingConnection)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _initialize(self, password: str) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pending_requests (
                    handle_hash TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    redirect_uri_explicit INTEGER NOT NULL,
                    state TEXT,
                    code_challenge TEXT NOT NULL,
                    scopes TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS authorization_codes (
                    code_hash TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    redirect_uri TEXT NOT NULL,
                    redirect_uri_explicit INTEGER NOT NULL,
                    code_challenge TEXT NOT NULL,
                    scopes TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    consumed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS access_tokens (
                    token_hash TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    scopes TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS refresh_tokens (
                    token_hash TEXT PRIMARY KEY,
                    client_id TEXT NOT NULL,
                    scopes TEXT NOT NULL,
                    resource TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    access_token_hash TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0
                );
                """
            )
            connection.execute("BEGIN IMMEDIATE")
            stored_salt = connection.execute(
                "SELECT value FROM settings WHERE key = 'password_salt'"
            ).fetchone()
            stored_hash = connection.execute(
                "SELECT value FROM settings WHERE key = 'password_hash'"
            ).fetchone()

            password_matches = False
            if stored_salt and stored_hash:
                salt = bytes.fromhex(stored_salt["value"])
                current_hash = self._password_hash(password, salt)
                if hmac.compare_digest(current_hash, bytes.fromhex(stored_hash["value"])):
                    self._password_digest = current_hash
                    password_matches = True

            if not password_matches:
                salt = secrets.token_bytes(16)
                current_hash = self._password_hash(password, salt)
                connection.execute("DELETE FROM pending_requests")
                connection.execute("DELETE FROM authorization_codes")
                connection.execute("DELETE FROM access_tokens")
                connection.execute("DELETE FROM refresh_tokens")
                connection.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES ('password_salt', ?)",
                    (salt.hex(),),
                )
                connection.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES ('password_hash', ?)",
                    (current_hash.hex(),),
                )
                self._password_digest = current_hash

            configuration = json.dumps(
                [self.public_url, self.issuer, self.redirect_uri, CLIENT_ID, self.client_auth_method],
                separators=(",", ":"),
            ).encode("utf-8")
            if self.client_secret:
                configuration += b"\0" + self.client_secret.encode("utf-8")
            config_fingerprint = hmac.new(self._password_digest, configuration, hashlib.sha256).hexdigest()
            stored_config = connection.execute(
                "SELECT value FROM settings WHERE key = 'configuration_fingerprint'"
            ).fetchone()
            if stored_config is None or not hmac.compare_digest(config_fingerprint, stored_config["value"]):
                connection.execute("DELETE FROM pending_requests")
                connection.execute("DELETE FROM authorization_codes")
                connection.execute("DELETE FROM access_tokens")
                connection.execute("DELETE FROM refresh_tokens")
                connection.execute(
                    "INSERT OR REPLACE INTO settings (key, value) VALUES ('configuration_fingerprint', ?)",
                    (config_fingerprint,),
                )

        self.database_path.chmod(0o600)

    @staticmethod
    def _password_hash(password: str, salt: bytes) -> bytes:
        return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2**14, r=8, p=1, dklen=32)

    @staticmethod
    def _hash(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def _cleanup(connection: sqlite3.Connection, now: float) -> None:
        connection.execute("DELETE FROM pending_requests WHERE expires_at <= ?", (now,))
        connection.execute("DELETE FROM authorization_codes WHERE expires_at <= ? OR consumed = 1", (now,))
        connection.execute("DELETE FROM access_tokens WHERE expires_at <= ? OR revoked = 1", (now,))
        connection.execute("DELETE FROM refresh_tokens WHERE expires_at <= ? OR revoked = 1", (now,))

    @staticmethod
    def _scopes(value: str) -> list[str]:
        return json.loads(value)

    def get_pending(self, handle: str) -> AuthorizationParams | None:
        """Return a live authorization request associated with a login-page handle."""
        if not isinstance(handle, str) or not handle or len(handle) > 256:
            return None
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM pending_requests WHERE handle_hash = ? AND expires_at > ?",
                (self._hash(handle), time.time()),
            ).fetchone()
        if row is None:
            return None
        return AuthorizationParams(
            state=row["state"],
            scopes=self._scopes(row["scopes"]),
            code_challenge=row["code_challenge"],
            redirect_uri=AnyUrl(row["redirect_uri"]),
            redirect_uri_provided_explicitly=bool(row["redirect_uri_explicit"]),
            resource=row["resource"],
        )

    def approve(self, handle: str) -> str | None:
        """Consume one pending request and return its one-time authorization redirect."""
        if not isinstance(handle, str) or not handle or len(handle) > 256:
            return None

        now = time.time()
        handle_hash = self._hash(handle)
        authorization_code = secrets.token_urlsafe(32)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._cleanup(connection, now)
            row = connection.execute(
                "SELECT * FROM pending_requests WHERE handle_hash = ? AND expires_at > ?",
                (handle_hash, now),
            ).fetchone()
            if row is None:
                connection.execute("DELETE FROM pending_requests WHERE expires_at <= ?", (now,))
                return None

            connection.execute("DELETE FROM pending_requests WHERE handle_hash = ?", (handle_hash,))
            connection.execute(
                """INSERT INTO authorization_codes (
                    code_hash, client_id, redirect_uri, redirect_uri_explicit,
                    code_challenge, scopes, resource, subject, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    self._hash(authorization_code),
                    row["client_id"],
                    row["redirect_uri"],
                    row["redirect_uri_explicit"],
                    row["code_challenge"],
                    row["scopes"],
                    row["resource"],
                    OWNER_SUBJECT,
                    now + AUTHORIZATION_CODE_TTL,
                ),
            )

        return construct_redirect_uri(
            row["redirect_uri"],
            code=authorization_code,
            state=row["state"],
            iss=self.issuer,
        )

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if client_id != CLIENT_ID:
            return None
        return OAuthClientInformationFull(
            client_id=CLIENT_ID,
            client_secret=self.client_secret,
            client_id_issued_at=0,
            token_endpoint_auth_method=self.client_auth_method,
            redirect_uris=[AnyUrl(self.redirect_uri)],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope=" ".join(SUPPORTED_SCOPES),
        )

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        raise NotImplementedError("Only the configured ChatGPT OAuth client is supported.")

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if client.client_id != CLIENT_ID or str(params.redirect_uri) != self.redirect_uri:
            raise AuthorizeError("unauthorized_client", "The OAuth client or redirect URI is not configured.")
        if params.resource != self.public_url:
            raise AuthorizeError("invalid_request", "The requested resource does not match this MCP server.")

        scopes = params.scopes or list(SUPPORTED_SCOPES)
        if not scopes or any(scope not in SUPPORTED_SCOPES for scope in scopes):
            raise AuthorizeError("invalid_scope", "The request contains an unsupported read permission.")
        if not params.code_challenge or len(params.code_challenge) > 128:
            raise AuthorizeError("invalid_request", "A valid PKCE S256 challenge is required.")

        handle = secrets.token_urlsafe(32)
        with self._connect() as connection:
            now = time.time()
            connection.execute("BEGIN IMMEDIATE")
            self._cleanup(connection, now)
            pending_count = connection.execute("SELECT COUNT(*) FROM pending_requests").fetchone()[0]
            if pending_count >= MAX_PENDING_AUTHORIZATIONS:
                raise AuthorizeError("temporarily_unavailable", "Too many sign-in requests are pending.")
            connection.execute(
                """INSERT INTO pending_requests (
                    handle_hash, client_id, redirect_uri, redirect_uri_explicit,
                    state, code_challenge, scopes, resource, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    self._hash(handle),
                    client.client_id,
                    str(params.redirect_uri),
                    int(params.redirect_uri_provided_explicitly),
                    params.state,
                    params.code_challenge,
                    json.dumps(scopes),
                    self.public_url,
                    now + AUTHORIZATION_CODE_TTL,
                ),
            )

        return f"{self.login_url}?request={quote(handle)}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM authorization_codes
                WHERE code_hash = ? AND client_id = ? AND consumed = 0 AND expires_at > ?""",
                (self._hash(authorization_code), client.client_id, time.time()),
            ).fetchone()
        if row is None:
            return None
        return AuthorizationCode(
            code=authorization_code,
            client_id=row["client_id"],
            redirect_uri=AnyUrl(row["redirect_uri"]),
            redirect_uri_provided_explicitly=bool(row["redirect_uri_explicit"]),
            code_challenge=row["code_challenge"],
            scopes=self._scopes(row["scopes"]),
            resource=row["resource"],
            subject=row["subject"],
            expires_at=row["expires_at"],
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        now = time.time()
        access_token = secrets.token_urlsafe(32)
        refresh_token = secrets.token_urlsafe(32)
        access_hash = self._hash(access_token)
        refresh_hash = self._hash(refresh_token)
        code_hash = self._hash(authorization_code.code)

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._cleanup(connection, now)
            row = connection.execute(
                "SELECT * FROM authorization_codes WHERE code_hash = ? AND consumed = 0 AND expires_at > ?",
                (code_hash, now),
            ).fetchone()
            if row is None or row["client_id"] != client.client_id:
                raise TokenError("invalid_grant", "The authorization code has expired or was already used.")
            if row["resource"] != self.public_url:
                raise TokenError("invalid_grant", "The authorization code targets another resource.")
            if row["scopes"] != json.dumps(authorization_code.scopes):
                raise TokenError("invalid_grant", "The authorization code scope does not match.")
            if not hmac.compare_digest(row["code_challenge"], authorization_code.code_challenge):
                raise TokenError("invalid_grant", "The authorization code challenge does not match.")

            updated = connection.execute(
                "UPDATE authorization_codes SET consumed = 1 WHERE code_hash = ? AND consumed = 0",
                (code_hash,),
            ).rowcount
            if updated != 1:
                raise TokenError("invalid_grant", "The authorization code was already used.")

            scopes = row["scopes"]
            subject = row["subject"]
            connection.execute(
                """INSERT INTO access_tokens
                (token_hash, client_id, scopes, resource, subject, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (access_hash, row["client_id"], scopes, row["resource"], subject, now + ACCESS_TOKEN_TTL),
            )
            connection.execute(
                """INSERT INTO refresh_tokens
                (token_hash, client_id, scopes, resource, subject, access_token_hash, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    refresh_hash,
                    row["client_id"],
                    scopes,
                    row["resource"],
                    subject,
                    access_hash,
                    now + REFRESH_TOKEN_TTL,
                ),
            )

        return OAuthToken(
            access_token=access_token,
            expires_in=ACCESS_TOKEN_TTL,
            scope=" ".join(self._scopes(scopes)),
            refresh_token=refresh_token,
        )

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM refresh_tokens
                WHERE token_hash = ? AND client_id = ? AND revoked = 0 AND expires_at > ?""",
                (self._hash(refresh_token), client.client_id, time.time()),
            ).fetchone()
        if row is None:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=self._scopes(row["scopes"]),
            expires_at=int(row["expires_at"]),
            resource=row["resource"],
            subject=row["subject"],
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        now = time.time()
        old_refresh_hash = self._hash(refresh_token.token)
        access_token = secrets.token_urlsafe(32)
        next_refresh_token = secrets.token_urlsafe(32)
        access_hash = self._hash(access_token)
        next_refresh_hash = self._hash(next_refresh_token)

        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            self._cleanup(connection, now)
            row = connection.execute(
                """SELECT * FROM refresh_tokens
                WHERE token_hash = ? AND client_id = ? AND revoked = 0 AND expires_at > ?""",
                (old_refresh_hash, client.client_id, now),
            ).fetchone()
            if row is None:
                raise TokenError("invalid_grant", "The refresh token has expired or was already used.")
            granted_scopes = self._scopes(row["scopes"])
            if any(scope not in granted_scopes for scope in scopes):
                raise TokenError("invalid_scope", "The refresh request includes an unapproved permission.")
            if row["resource"] != self.public_url:
                raise TokenError("invalid_grant", "The refresh token targets another resource.")

            revoked = connection.execute(
                "UPDATE refresh_tokens SET revoked = 1 WHERE token_hash = ? AND revoked = 0",
                (old_refresh_hash,),
            ).rowcount
            if revoked != 1:
                raise TokenError("invalid_grant", "The refresh token was already used.")
            connection.execute(
                "UPDATE access_tokens SET revoked = 1 WHERE token_hash = ?",
                (row["access_token_hash"],),
            )
            encoded_scopes = json.dumps(scopes)
            connection.execute(
                """INSERT INTO access_tokens
                (token_hash, client_id, scopes, resource, subject, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (access_hash, row["client_id"], encoded_scopes, row["resource"], row["subject"], now + ACCESS_TOKEN_TTL),
            )
            connection.execute(
                """INSERT INTO refresh_tokens
                (token_hash, client_id, scopes, resource, subject, access_token_hash, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    next_refresh_hash,
                    row["client_id"],
                    encoded_scopes,
                    row["resource"],
                    row["subject"],
                    access_hash,
                    now + REFRESH_TOKEN_TTL,
                ),
            )

        return OAuthToken(
            access_token=access_token,
            expires_in=ACCESS_TOKEN_TTL,
            scope=" ".join(scopes),
            refresh_token=next_refresh_token,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        with self._connect() as connection:
            row = connection.execute(
                """SELECT * FROM access_tokens
                WHERE token_hash = ? AND revoked = 0 AND expires_at > ?""",
                (self._hash(token), time.time()),
            ).fetchone()
        if row is None or row["resource"] != self.public_url:
            return None
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=self._scopes(row["scopes"]),
            expires_at=int(row["expires_at"]),
            resource=row["resource"],
            subject=row["subject"],
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        token_hash = self._hash(token.token)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            access_row = connection.execute(
                "SELECT token_hash FROM access_tokens WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
            if access_row:
                connection.execute("UPDATE access_tokens SET revoked = 1 WHERE token_hash = ?", (token_hash,))
                connection.execute("UPDATE refresh_tokens SET revoked = 1 WHERE access_token_hash = ?", (token_hash,))
            else:
                refresh_row = connection.execute(
                    "SELECT access_token_hash FROM refresh_tokens WHERE token_hash = ?",
                    (token_hash,),
                ).fetchone()
                if refresh_row:
                    connection.execute("UPDATE refresh_tokens SET revoked = 1 WHERE token_hash = ?", (token_hash,))
                    connection.execute(
                        "UPDATE access_tokens SET revoked = 1 WHERE token_hash = ?",
                        (refresh_row["access_token_hash"],),
                    )
