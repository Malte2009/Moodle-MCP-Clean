import base64
import hashlib
import time
import unittest
from urllib.parse import parse_qs, urlsplit

from httpx import ASGITransport, AsyncClient
from mcp.server.auth.provider import AuthorizationCode
from mcp.server.auth.routes import create_auth_routes
from mcp.server.auth.settings import ClientRegistrationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl, AnyUrl
from starlette.applications import Starlette

from oauth_routes import configure_oauth_routes


PUBLIC_URL = "https://school.example.org/mcp"
REDIRECT_URI = "https://chatgpt.com/connector/oauth/callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
SCOPES = ["moodle:read", "webuntis:read"]


class FakeProvider:
    def __init__(self, secret=None):
        self.client = OAuthClientInformationFull(
            client_id="chatgpt",
            client_secret=secret,
            token_endpoint_auth_method="client_secret_post" if secret else "none",
            redirect_uris=[AnyUrl(REDIRECT_URI)],
            scope=" ".join(SCOPES),
        )
        self.authorized = None
        self.exchange_count = 0

    async def get_client(self, client_id):
        return self.client if client_id == "chatgpt" else None

    async def authorize(self, client, params):
        self.authorized = params
        return "https://school.example.org/login?request=test"

    async def load_authorization_code(self, client, code):
        return AuthorizationCode(
            code=code,
            scopes=SCOPES,
            expires_at=time.time() + 60,
            client_id="chatgpt",
            code_challenge=CHALLENGE,
            redirect_uri=AnyUrl(REDIRECT_URI),
            redirect_uri_provided_explicitly=True,
            resource=PUBLIC_URL,
        )

    async def exchange_authorization_code(self, client, code):
        self.exchange_count += 1
        return OAuthToken(access_token="access", refresh_token="refresh", expires_in=600)


class OAuthRoutesTests(unittest.IsolatedAsyncioTestCase):
    def client(self, secret=None):
        self.provider = FakeProvider(secret)
        app = Starlette(routes=create_auth_routes(
            self.provider,
            AnyHttpUrl("https://school.example.org/"),
            client_registration_options=ClientRegistrationOptions(enabled=False, valid_scopes=SCOPES),
        ))
        configure_oauth_routes(app, self.provider, PUBLIC_URL, secret, SCOPES)
        return AsyncClient(transport=ASGITransport(app=app), base_url="https://school.example.org")

    def token_form(self, **changes):
        form = dict(grant_type="authorization_code", client_id="chatgpt", code="one-time",
                    redirect_uri=REDIRECT_URI, code_verifier=VERIFIER, resource=PUBLIC_URL)
        form.update(changes)
        return form

    def authorize_form(self, **changes):
        form = dict(client_id="chatgpt", response_type="code", redirect_uri=REDIRECT_URI,
                    code_challenge=CHALLENGE, code_challenge_method="S256", scope=" ".join(SCOPES),
                    resource=PUBLIC_URL, state="state-value")
        form.update(changes)
        return form

    async def test_metadata_matches_public_or_confidential_client(self):
        for secret, methods in [(None, ["none"]), ("secret", ["client_secret_post", "client_secret_basic"])]:
            async with self.client(secret) as client:
                response = await client.get("/.well-known/oauth-authorization-server")
                self.assertEqual(response.status_code, 200)
                body = response.json()
                self.assertEqual(body["issuer"], "https://school.example.org/")
                self.assertEqual(body["token_endpoint_auth_methods_supported"], methods)
                self.assertEqual(body["code_challenge_methods_supported"], ["S256"])
                self.assertEqual(body["scopes_supported"], SCOPES)
                self.assertTrue(body["authorization_response_iss_parameter_supported"])
                self.assertNotIn("registration_endpoint", body)

    async def test_public_client_exchanges_code_with_pkce(self):
        async with self.client() as client:
            response = await client.post("/token", data=self.token_form())
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["access_token"], "access")
            self.assertEqual(response.headers["cache-control"], "no-store")

    async def test_basic_auth_works_without_body_client_id(self):
        async with self.client("secret") as client:
            form = self.token_form()
            del form["client_id"]
            basic = base64.b64encode(b"chatgpt:secret").decode()
            response = await client.post("/token", data=form, headers={"Authorization": f"Basic {basic}"})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(self.provider.exchange_count, 1)

    async def test_post_secret_is_validated(self):
        async with self.client("secret") as client:
            denied = await client.post("/token", data=self.token_form(client_secret="wrong"))
            self.assertEqual(denied.status_code, 401)
            allowed = await client.post("/token", data=self.token_form(client_secret="secret"))
            self.assertEqual(allowed.status_code, 200)

    async def test_conflicting_authentication_is_rejected(self):
        async with self.client("secret") as client:
            basic = base64.b64encode(b"chatgpt:secret").decode()
            for form in [self.token_form(client_id="another"), self.token_form(client_secret="secret")]:
                response = await client.post("/token", data=form, headers={"Authorization": f"Basic {basic}"})
                self.assertEqual(response.status_code, 401)
            self.assertEqual(self.provider.exchange_count, 0)

    async def test_wrong_resource_or_duplicate_parameters_cannot_exchange(self):
        async with self.client() as client:
            for form in [self.token_form(resource="https://attacker.example/mcp"), self.token_form(code_verifier="x")]:
                response = await client.post("/token", data=form)
                self.assertEqual(response.status_code, 400)
            response = await client.post("/token", content="client_id=chatgpt&client_id=attacker", headers={"Content-Type": "application/x-www-form-urlencoded"})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(self.provider.exchange_count, 0)

    async def test_valid_authorize_request_and_strict_callback_pkce_resource(self):
        async with self.client() as client:
            response = await client.get("/authorize", params=self.authorize_form())
            self.assertEqual(response.status_code, 302)
            self.assertEqual(self.provider.authorized.state, "state-value")
            for changes in [dict(redirect_uri="https://attacker.example/callback"), dict(resource="https://attacker.example/mcp"), dict(code_challenge_method="plain"), dict(code_challenge="short")]:
                response = await client.get("/authorize", params=self.authorize_form(**changes))
                self.assertEqual(response.status_code, 400, response.text)
                self.assertNotIn("location", response.headers)

    async def test_body_limit_and_content_type(self):
        async with self.client() as client:
            response = await client.post("/token", content=b"x" * 20000)
            self.assertEqual(response.status_code, 413)
            response = await client.post("/token", json=self.token_form())
            self.assertEqual(response.status_code, 400)

    async def test_authorization_error_redirect_identifies_issuer(self):
        async with self.client() as client:
            response = await client.get("/authorize", params=self.authorize_form(scope="admin"))
            self.assertEqual(response.status_code, 302)
            query = parse_qs(urlsplit(response.headers["location"]).query)
            self.assertEqual(query["error"], ["invalid_scope"])
            self.assertEqual(query["state"], ["state-value"])
            self.assertEqual(query["iss"], ["https://school.example.org/"])


if __name__ == "__main__":
    unittest.main()
