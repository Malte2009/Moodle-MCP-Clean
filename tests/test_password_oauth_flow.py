"""Exercise the built-in OAuth provider through its public HTTP entry points."""

import asyncio
import base64
import hashlib
import secrets
import socket
import tempfile
import unittest
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import uvicorn
from playwright.async_api import async_playwright

from server import ConfigurationError, ServerConfig, build_server


CALLBACK = "https://client.example/callback"
PASSWORD = "a dedicated test password"


@asynccontextmanager
async def callback_server():
    """Stand in for ChatGPT on a distinct, local origin."""
    async def callback(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 9\r\nConnection: close\r\n\r\nConnected")
            await writer.drain()
        finally:
            writer.close()

    async with await asyncio.start_server(callback, "127.0.0.1", 0) as server:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/callback"


class CourseFixture:
    async def list_courses(self):
        return "# Courses\n- Mathematics"


class PasswordOAuthTests(unittest.TestCase):
    def test_invalid_or_mixed_settings_fail_closed(self):
        settings = {
            "MCP_PUBLIC_URL": "https://school.example/mcp",
            "MCP_LOGIN_PASSWORD": PASSWORD,
            "MCP_OAUTH_REDIRECT_URI": CALLBACK,
        }
        for override in (
            {"MCP_LOGIN_PASSWORD": "short"},
            {"MCP_OAUTH_CLIENT_SECRET": "short"},
            {"MCP_OAUTH_REDIRECT_URI": "http://client.example/callback"},
            {"MCP_AUTH_ISSUER": "https://other.example"},
            {"MCP_OAUTH_REDIRECT_URI": ""},
        ):
            with self.subTest(key=list(override)), self.assertRaises(ConfigurationError):
                ServerConfig.from_environ(settings | override)
        config = ServerConfig.from_environ(settings)
        self.assertNotIn(PASSWORD, repr(config))
        self.assertEqual(config.issuer, "https://school.example/")

    def test_browser_login_token_refresh_and_scoped_tool_access(self):
        asyncio.run(self.browser_flow())

    async def browser_flow(self):
        async with callback_server() as callback:
            await self.exercise_flow(callback)

    async def exercise_flow(self, callback):
        with tempfile.TemporaryDirectory() as state_dir, socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
            resource = origin + "/mcp"
            client_secret = secrets.token_urlsafe(32)
            config = ServerConfig.from_environ({
                "MCP_PUBLIC_URL": resource,
                "MCP_LOGIN_PASSWORD": PASSWORD,
                "MCP_OAUTH_REDIRECT_URI": callback,
                "MCP_OAUTH_CLIENT_SECRET": client_secret,
                "MCP_OAUTH_STATE_DIR": state_dir,
            })
            app = build_server(config, moodle=CourseFixture()).streamable_http_app()
            local = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
            runner = asyncio.create_task(local.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(15):
                    while not local.started:
                        if runner.done():
                            await runner
                            self.fail("Local OAuth server stopped during startup.")
                        await asyncio.sleep(0.01)
                async with httpx.AsyncClient(base_url=origin, trust_env=False) as client:
                    prm = (await client.get("/.well-known/oauth-protected-resource/mcp")).json()
                    self.assertEqual(prm["authorization_servers"], [config.issuer])
                    metadata = (await client.get("/.well-known/oauth-authorization-server")).json()
                    self.assertEqual(metadata["issuer"], config.issuer)
                    verifier = secrets.token_urlsafe(48)
                    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
                    params = {
                        "client_id": "chatgpt", "response_type": "code", "redirect_uri": callback,
                        "resource": resource, "scope": "moodle:read", "state": "client-state",
                        "code_challenge_method": "S256", "code_challenge": challenge,
                    }
                    async with async_playwright() as playwright:
                        browser = await playwright.chromium.launch()
                        try:
                            page = await browser.new_page(viewport={"width": 1200, "height": 850})
                            await page.goto(metadata["authorization_endpoint"] + "?" + urlencode(params))
                            self.assertTrue(await page.locator('input[type="password"]').is_visible())
                            await page.set_viewport_size({"width": 375, "height": 800})
                            self.assertTrue(await page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
                            await page.locator('input[type="password"]').fill("incorrect password")
                            await page.get_by_role("button").click()
                            await page.get_by_role("alert").wait_for(timeout=5000)
                            await page.locator('input[type="password"]').fill(PASSWORD)
                            self.assertTrue(await page.get_by_role("button").first.is_visible())
                            await page.get_by_role("button").first.click()
                            await page.wait_for_url(callback + "*", timeout=10000)
                            query = parse_qs(urlsplit(page.url).query)
                        finally:
                            await browser.close()
                    self.assertEqual(query["state"], ["client-state"])
                    self.assertEqual(query["iss"], [config.issuer])
                    token_url = metadata["token_endpoint"]
                    exchange = {
                        "grant_type": "authorization_code", "code": query["code"][0],
                        "code_verifier": verifier, "redirect_uri": callback, "resource": resource,
                    }
                    auth = ("chatgpt", client_secret)
                    response = await client.post(token_url, data=exchange, auth=auth)
                    self.assertEqual(response.status_code, 200, response.text)
                    refresh = response.json()["refresh_token"]
                    response = await client.post(token_url, data=exchange, auth=auth)
                    self.assertEqual(response.status_code, 400)
                    response = await client.post(token_url, data={
                        "grant_type": "refresh_token", "refresh_token": refresh, "resource": resource,
                    }, auth=auth)
                    self.assertEqual(response.status_code, 200, response.text)
                    for name in ("list_courses", "list_homework"):
                        result = await client.post("/mcp", headers={
                            "Authorization": f"Bearer {response.json()['access_token']}",
                            "Accept": "application/json, text/event-stream",
                        }, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": name, "arguments": {}}})
                        payload = result.json()["result"]
                        if name == "list_courses":
                            self.assertIn("Mathematics", payload["content"][0]["text"])
                        else:
                            self.assertTrue(payload["isError"])
                            self.assertIn("webuntis:read", payload["_meta"]["mcp/www_authenticate"][0])
            finally:
                local.should_exit = True
                await runner
