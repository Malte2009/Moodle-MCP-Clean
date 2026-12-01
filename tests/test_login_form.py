import re
import unittest

from mcp.server.auth.provider import AuthorizationParams
from pydantic import AnyUrl
from starlette.applications import Starlette
from starlette.testclient import TestClient

from login_form import build_login_route


ORIGIN = "https://mcp.example.org"
PENDING = AuthorizationParams(
    state="state-value",
    scopes=["moodle:read", "webuntis:read", "<img src=x onerror=alert(1)>"],
    code_challenge="challenge",
    redirect_uri=AnyUrl("https://chatgpt.com/callback"),
    redirect_uri_provided_explicitly=True,
)


class FakeProvider:
    def __init__(self):
        self.pending = {"first": PENDING, "second": PENDING}
        self.approved = []

    def get_pending(self, handle):
        return self.pending.get(handle)

    def approve(self, handle):
        if handle not in self.pending:
            return None
        self.approved.append(handle)
        return f"https://chatgpt.com/callback?code=auth-code&state={handle}"


class LoginFormTests(unittest.TestCase):
    def setUp(self):
        self.provider = FakeProvider()
        self.client = TestClient(Starlette(routes=[build_login_route(self.provider, "correct horse", ORIGIN)]), base_url=ORIGIN)

    def get_form(self, handle="first"):
        response = self.client.get(f"/login?request={handle}")
        self.assertEqual(response.status_code, 200)
        csrf = re.search(r'name="csrf" value="([^"]+)"', response.text).group(1)
        return response, csrf

    def post_form(self, csrf, handle="first", password="correct horse", origin=ORIGIN):
        return self.client.post(
            "/login",
            data={"request": handle, "csrf": csrf, "password": password},
            headers={"Origin": origin},
            follow_redirects=False,
        )

    def test_get_shows_escaped_scopes_and_sets_short_lived_secure_csrf_cookie(self):
        response, _ = self.get_form()

        self.assertIn("Read Moodle courses, course materials, assignments, and files.", response.text)
        self.assertIn("private inbox messages", response.text)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", response.text)
        self.assertNotIn("<img src=x", response.text)
        self.assertIn("Dedicated MCP password", response.text)
        self.assertNotIn("school password", response.text)
        self.assertIn("form-action 'self' https://chatgpt.com", response.headers["content-security-policy"])
        self.assertIn('name="request" value="first"', response.text)
        self.assertIn('name="password"', response.text)

        cookie = response.cookies.get("__Host-mcp-login-csrf")
        self.assertTrue(cookie)
        self.assertTrue(response.headers["set-cookie"].lower().find("secure") >= 0)
        self.assertTrue(response.headers["set-cookie"].lower().find("httponly") >= 0)
        self.assertIn("samesite=lax", response.headers["set-cookie"].lower())
        self.assertIn("max-age=600", response.headers["set-cookie"].lower())
        self.assert_security_headers(response)

    def test_valid_password_redirects_to_oauth_callback(self):
        _, csrf = self.get_form()

        response = self.post_form(csrf)

        self.assertEqual(response.status_code, 303)
        self.assertEqual(response.headers["location"], "https://chatgpt.com/callback?code=auth-code&state=first")
        self.assertEqual(self.provider.approved, ["first"])
        self.assertNotIn("max-age=0", response.headers.get("set-cookie", "").lower())
        self.assert_security_headers(response)

    def test_wrong_password_is_rejected_and_does_not_approve(self):
        _, csrf = self.get_form()

        response = self.post_form(csrf, password="wrong")

        self.assertEqual(response.status_code, 401)
        self.assertIn("The password was not accepted.", response.text)
        self.assertEqual(self.provider.approved, [])
        self.assert_security_headers(response)

    def test_csrf_token_is_bound_to_the_pending_authorization_request(self):
        _, csrf_first = self.get_form("first")
        _, csrf_second = self.get_form("second")

        response = self.post_form(csrf_second, handle="first")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.provider.approved, [])

    def test_concurrent_pending_requests_share_a_short_lived_csrf_cookie(self):
        _, csrf_first = self.get_form("first")
        _, csrf_second = self.get_form("second")

        first = self.post_form(csrf_first, handle="first")
        second = self.post_form(csrf_second, handle="second")

        self.assertEqual(first.status_code, 303)
        self.assertEqual(second.status_code, 303)
        self.assertEqual(self.provider.approved, ["first", "second"])

    def test_non_ascii_csrf_value_is_rejected_without_crashing(self):
        self.get_form()

        response = self.post_form("é")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.provider.approved, [])

    def test_post_requires_same_origin(self):
        _, csrf = self.get_form()

        response = self.post_form(csrf, origin="https://attacker.example")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.provider.approved, [])

    def test_five_failed_passwords_are_allowed_then_the_source_is_throttled(self):
        _, csrf = self.get_form()

        for _ in range(5):
            response = self.post_form(csrf, password="wrong")
            self.assertEqual(response.status_code, 401)

        response = self.post_form(csrf, password="correct horse")

        self.assertEqual(response.status_code, 429)
        self.assertEqual(self.provider.approved, [])
        self.assertIn("retry-after", response.headers)

    def test_unknown_or_expired_request_is_rejected(self):
        response = self.client.get("/login?request=unknown")

        self.assertEqual(response.status_code, 400)
        self.assertNotIn("set-cookie", response.headers)
        self.assert_security_headers(response)

    def test_post_rejects_missing_or_malformed_form(self):
        _, csrf = self.get_form()

        missing = self.client.post(
            "/login",
            content="password=correct",
            headers={"Origin": ORIGIN, "Content-Type": "application/x-www-form-urlencoded"},
        )
        malformed = self.client.post(
            "/login",
            content="x" * 9000,
            headers={"Origin": ORIGIN, "Content-Type": "application/x-www-form-urlencoded"},
        )

        self.assertEqual(missing.status_code, 400)
        self.assertEqual(malformed.status_code, 413)
        self.assertEqual(self.provider.approved, [])

    def assert_security_headers(self, response):
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(response.headers["referrer-policy"], "same-origin")
        self.assertEqual(response.headers["x-content-type-options"], "nosniff")
        self.assertEqual(response.headers["x-frame-options"], "DENY")
        self.assertIn("frame-ancestors 'none'", response.headers["content-security-policy"])
        self.assertIn("style-src 'sha256-", response.headers["content-security-policy"])


if __name__ == "__main__":
    unittest.main()
