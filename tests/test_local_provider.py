import asyncio
import base64
import hashlib
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from mcp.server.auth.provider import AuthorizationParams, AuthorizeError, TokenError
from mcp.shared.auth import OAuthToken
from pydantic import AnyUrl

from local_provider import CLIENT_ID, LocalProvider


class LocalProviderTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.temporary_directory.name)
        self.public_url = "https://school-mcp.example.org/mcp"
        self.redirect_uri = "https://chatgpt.com/connector_platform_oauth_redirect"
        self.provider = LocalProvider(
            self.public_url,
            self.redirect_uri,
            self.state_dir,
            "a dedicated test password",
        )
        self.client = asyncio.run(self.provider.get_client(CLIENT_ID))

    def tearDown(self):
        self.temporary_directory.cleanup()

    def make_params(self, *, scopes=None, resource=None, redirect_uri=None):
        challenge = base64.urlsafe_b64encode(hashlib.sha256(b"pkce verifier").digest()).decode().rstrip("=")
        return AuthorizationParams(
            state="client-state-123",
            scopes=scopes,
            code_challenge=challenge,
            redirect_uri=AnyUrl(redirect_uri or self.redirect_uri),
            redirect_uri_provided_explicitly=True,
            resource=resource or self.public_url,
        )

    def start_authorization(self, params=None):
        login_url = asyncio.run(self.provider.authorize(self.client, params or self.make_params()))
        handle = parse_qs(urlsplit(login_url).query)["request"][0]
        return handle

    def approve(self, handle):
        callback = self.provider.approve(handle)
        self.assertIsNotNone(callback)
        query = parse_qs(urlsplit(callback).query)
        return callback, query["code"][0]

    def issue_tokens(self):
        handle = self.start_authorization(self.make_params(scopes=["webuntis:read"]))
        _, code = self.approve(handle)
        auth_code = asyncio.run(self.provider.load_authorization_code(self.client, code))
        self.assertIsNotNone(auth_code)
        token_response = asyncio.run(self.provider.exchange_authorization_code(self.client, auth_code))
        return token_response

    def test_uses_a_fixed_chatgpt_client_and_optional_confidential_secret(self):
        self.assertIsNone(asyncio.run(self.provider.get_client("other-client")))
        self.assertEqual(self.client.token_endpoint_auth_method, "none")
        self.assertEqual([str(uri) for uri in self.client.redirect_uris], [self.redirect_uri])

        confidential_provider = LocalProvider(
            self.public_url,
            self.redirect_uri,
            self.state_dir / "confidential",
            "another dedicated password",
            client_secret="configured-client-secret",
        )
        confidential_client = asyncio.run(confidential_provider.get_client(CLIENT_ID))
        self.assertEqual(confidential_client.token_endpoint_auth_method, "client_secret_post")
        self.assertEqual(confidential_client.client_secret, "configured-client-secret")

    def test_authorization_requires_exact_resource_redirect_and_supported_scopes(self):
        with self.assertRaises(AuthorizeError):
            asyncio.run(self.provider.authorize(self.client, self.make_params(resource="https://other.example/mcp")))
        with self.assertRaises(AuthorizeError):
            asyncio.run(
                self.provider.authorize(
                    self.client,
                    self.make_params(redirect_uri="https://attacker.example/callback"),
                )
            )
        with self.assertRaises(AuthorizeError):
            asyncio.run(self.provider.authorize(self.client, self.make_params(scopes=["moodle:write"])))

    def test_login_approval_issues_one_time_pkce_code_and_bound_tokens(self):
        handle = self.start_authorization(self.make_params(scopes=["webuntis:read"]))
        pending = self.provider.get_pending(handle)
        self.assertIsNotNone(pending)
        self.assertEqual(pending.scopes, ["webuntis:read"])

        callback, code = self.approve(handle)
        query = parse_qs(urlsplit(callback).query)
        self.assertEqual(query["state"], ["client-state-123"])
        self.assertEqual(query["iss"], ["https://school-mcp.example.org/"])
        self.assertIsNone(self.provider.get_pending(handle))
        self.assertIsNone(self.provider.approve(handle))

        authorization_code = asyncio.run(self.provider.load_authorization_code(self.client, code))
        self.assertIsNotNone(authorization_code)
        issued = asyncio.run(self.provider.exchange_authorization_code(self.client, authorization_code))
        self.assertIsInstance(issued, OAuthToken)
        access = asyncio.run(self.provider.load_access_token(issued.access_token))
        self.assertEqual(access.scopes, ["webuntis:read"])
        self.assertEqual(access.resource, self.public_url)
        self.assertEqual(access.subject, "owner")

        with self.assertRaises(TokenError):
            asyncio.run(self.provider.exchange_authorization_code(self.client, authorization_code))

    def test_refresh_rotation_is_persistent_and_keeps_the_granted_scope(self):
        issued = self.issue_tokens()
        provider_after_restart = LocalProvider(
            self.public_url,
            self.redirect_uri,
            self.state_dir,
            "a dedicated test password",
        )
        client = asyncio.run(provider_after_restart.get_client(CLIENT_ID))
        old_access = asyncio.run(provider_after_restart.load_access_token(issued.access_token))
        old_refresh = asyncio.run(provider_after_restart.load_refresh_token(client, issued.refresh_token))
        self.assertIsNotNone(old_access)
        self.assertIsNotNone(old_refresh)

        rotated = asyncio.run(
            provider_after_restart.exchange_refresh_token(client, old_refresh, ["webuntis:read"])
        )
        self.assertIsNone(asyncio.run(provider_after_restart.load_access_token(issued.access_token)))
        self.assertIsNone(asyncio.run(provider_after_restart.load_refresh_token(client, issued.refresh_token)))
        self.assertEqual(
            asyncio.run(provider_after_restart.load_access_token(rotated.access_token)).scopes,
            ["webuntis:read"],
        )
        self.assertIsNotNone(asyncio.run(provider_after_restart.load_refresh_token(client, rotated.refresh_token)))

    def test_password_change_invalidates_pending_access_and_refresh_grants(self):
        pending_handle = self.start_authorization()
        issued = self.issue_tokens()
        changed_provider = LocalProvider(
            self.public_url,
            self.redirect_uri,
            self.state_dir,
            "a different dedicated password",
        )
        changed_client = asyncio.run(changed_provider.get_client(CLIENT_ID))

        self.assertIsNone(changed_provider.get_pending(pending_handle))
        self.assertIsNone(asyncio.run(changed_provider.load_access_token(issued.access_token)))
        self.assertIsNone(asyncio.run(changed_provider.load_refresh_token(changed_client, issued.refresh_token)))

    def test_changed_redirect_configuration_invalidates_existing_grants(self):
        issued = self.issue_tokens()
        changed_provider = LocalProvider(
            self.public_url,
            "https://chatgpt.com/new_redirect",
            self.state_dir,
            "a dedicated test password",
        )
        self.assertIsNone(asyncio.run(changed_provider.load_access_token(issued.access_token)))

    def test_pending_requests_are_capped_and_expired_records_are_removed(self):
        import sqlite3

        from local_provider import MAX_PENDING_AUTHORIZATIONS

        for _ in range(MAX_PENDING_AUTHORIZATIONS):
            self.start_authorization()
        with self.assertRaises(AuthorizeError):
            self.start_authorization()

        connection = sqlite3.connect(self.provider.database_path)
        try:
            connection.execute("UPDATE pending_requests SET expires_at = ?", (time.time() - 1,))
            connection.commit()
        finally:
            connection.close()
        self.start_authorization()


if __name__ == "__main__":
    unittest.main()
