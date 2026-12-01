import unittest
from unittest.mock import patch

import httpx

from untis_client import UntisClient, UntisError


class BrowserApiAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_token_exchange_uses_student_session_and_rejects_login_html(self):
        responses = iter(["<html>Sign in</html>", "header.payload.signature"])

        def respond(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.path, "/WebUntis/api/token/new")
            self.assertIn("JSESSIONID=student-session", request.headers["cookie"])
            return httpx.Response(200, text=next(responses))

        with patch.dict("os.environ", {"WEBUNTIS_HOST": "demo-school.webuntis.com", "WEBUNTIS_SCHOOL": "demo-school"}, clear=True):
            client = UntisClient(transport=httpx.MockTransport(respond))
        self.addAsyncCleanup(client.close)
        client._client.cookies.set("JSESSIONID", "student-session", domain="demo-school.webuntis.com", path="/WebUntis")
        with self.assertRaisesRegex(UntisError, "webuntis_invalid_response"):
            await client._bearer_headers()
        self.assertEqual(await client._bearer_headers(), {"Authorization": "Bearer header.payload.signature"})
