import asyncio
import datetime as dt
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import ASGITransport, AsyncClient

import server
from result_limits import MAX_RESULT_BYTES, text_page


class FakeJWKClient:
    def __init__(self, key):
        self.key = key

    def get_signing_key_from_jwt(self, token):
        return SimpleNamespace(key=self.key)


class FakeMoodle:
    session = None

    async def list_courses(self):
        return "# Courses"

    async def read_course(self, course_id):
        return f"# Course {course_id}"

    async def read_section(self, course_id, section):
        return f"# Section {course_id}/{section}"

    async def read_page(self, page_id):
        return f"# Page {page_id}"

    async def read_assignment(self, assignment_id):
        return f"# Assignment {assignment_id}"

    async def list_assignments(self, course_id=None):
        return f"# Assignments {course_id}"


class FakeUntis:
    async def read_timetable(self, start_date=None, end_date=None, changes_only=False):
        return f"# Timetable {start_date} {end_date} {changes_only}"

    async def list_exams(self, start_date=None, end_date=None):
        return f"# Exams {start_date} {end_date}"

    async def list_homework(self, start_date=None, end_date=None, open_only=False):
        return f"# Homework {start_date} {end_date} {open_only}"


class ServerConfigTests(unittest.TestCase):
    def setUp(self):
        self.env = {
            "MCP_PUBLIC_URL": "https://moodle-mcp.example.net/mcp",
            "MCP_AUTH_ISSUER": "https://login.example.net/tenant/",
            "MCP_AUTH_JWKS_URL": "https://login.example.net/tenant/keys",
            "MCP_AUTH_OWNER_SUBJECT": "student-123",
        }

    def test_loads_required_oauth_and_public_url_settings(self):
        config = server.ServerConfig.from_environ(self.env)

        self.assertEqual(config.public_url, self.env["MCP_PUBLIC_URL"])
        self.assertEqual(config.issuer, self.env["MCP_AUTH_ISSUER"])
        self.assertEqual(config.owner_subject, "student-123")
        self.assertEqual(config.port, 8000)
        self.assertEqual(config.allowed_hosts, ["moodle-mcp.example.net"])
        self.assertEqual(config.allowed_origins, ["https://moodle-mcp.example.net"])

    def test_preserves_an_origin_only_issuer_exactly(self):
        self.env["MCP_AUTH_ISSUER"] = "https://login.example.net"

        config = server.ServerConfig.from_environ(self.env)

        self.assertEqual(config.issuer, "https://login.example.net")

    def test_rejects_missing_oauth_configuration(self):
        with self.assertRaises(server.ConfigurationError):
            server.ServerConfig.from_environ({})

    def test_rejects_non_https_public_server_urls(self):
        self.env["MCP_PUBLIC_URL"] = "http://moodle-mcp.example.net/mcp"

        with self.assertRaises(server.ConfigurationError):
            server.ServerConfig.from_environ(self.env)

    def test_rejects_public_url_with_wrong_endpoint_or_query(self):
        for value in (
            "https://moodle-mcp.example.net/",
            "https://moodle-mcp.example.net/custom?token=secret",
            "https://user:pass@moodle-mcp.example.net/mcp",
        ):
            with self.subTest(value=value):
                self.env["MCP_PUBLIC_URL"] = value
                with self.assertRaises(server.ConfigurationError):
                    server.ServerConfig.from_environ(self.env)

    def test_allows_http_only_for_loopback_development(self):
        self.env["MCP_PUBLIC_URL"] = "http://127.0.0.1:8000/mcp"

        config = server.ServerConfig.from_environ(self.env)

        self.assertEqual(config.allowed_hosts, ["127.0.0.1:8000"])

    def test_rejects_invalid_port(self):
        self.env["MCP_PORT"] = "99999"

        with self.assertRaises(server.ConfigurationError):
            server.ServerConfig.from_environ(self.env)


class TokenVerifierTests(unittest.TestCase):
    def setUp(self):
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.public_key = self.private_key.public_key()
        self.issuer = "https://login.example.net/tenant/"
        self.audience = "https://moodle-mcp.example.net/mcp"
        self.verifier = server.JWTTokenVerifier(
            issuer=self.issuer,
            jwks_url="https://login.example.net/tenant/keys",
            audience=self.audience,
            owner_subject="student-123",
            jwks_client=FakeJWKClient(self.public_key),
        )

    def token(self, **overrides):
        now = dt.datetime.now(dt.timezone.utc)
        claims = {
            "iss": self.issuer,
            "aud": self.audience,
            "sub": "student-123",
            "iat": now,
            "exp": now + dt.timedelta(minutes=5),
            "scope": "openid moodle:read",
            "client_id": "mcp-client",
        }
        claims.update(overrides)
        return jwt.encode(claims, self.private_key, algorithm="RS256", headers={"kid": "test-key"})

    def verify(self, token):
        return asyncio.run(self.verifier.verify_token(token))

    def test_accepts_only_a_valid_owner_token_for_the_mcp_audience(self):
        access_token = self.verify(self.token())

        self.assertEqual(access_token.subject, "student-123")
        self.assertEqual(access_token.client_id, "mcp-client")
        self.assertIn("moodle:read", access_token.scopes)
        self.assertEqual(access_token.resource, self.audience)

    def test_accepts_standard_client_id_or_authorized_party_claim(self):
        self.assertIsNotNone(self.verify(self.token(azp="mcp-client", client_id=None)))
        self.assertIsNone(self.verify(self.token(client_id=None, azp=None)))

    def test_rejects_token_without_read_scope(self):
        self.assertIsNone(self.verify(self.token(scope="openid profile")))

    def test_accepts_each_provider_scope_and_rejects_tokens_without_either(self):
        for scope in ("moodle:read", "webuntis:read", "moodle:read webuntis:read"):
            with self.subTest(scope=scope):
                self.assertIsNotNone(self.verify(self.token(scope=scope)))
        self.assertIsNone(self.verify(self.token(scope="openid profile")))

    def test_rejects_other_subject(self):
        self.assertIsNone(self.verify(self.token(sub="another-student")))

    def test_rejects_wrong_audience_or_issuer(self):
        self.assertIsNone(self.verify(self.token(aud="https://other.example/mcp")))
        self.assertIsNone(self.verify(self.token(aud=[self.audience, "https://other.example/mcp"])))
        self.assertIsNone(self.verify(self.token(iss="https://untrusted.example/")))

    def test_rejects_expired_token(self):
        now = dt.datetime.now(dt.timezone.utc)
        self.assertIsNone(self.verify(self.token(exp=now - dt.timedelta(minutes=1))))

    def test_rejects_wrong_signature(self):
        other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        wrong_token = jwt.encode(
            {
                "iss": self.issuer,
                "aud": self.audience,
                "sub": "student-123",
                "iat": dt.datetime.now(dt.timezone.utc),
                "exp": dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=5),
                "scope": "moodle:read",
            },
            other_key,
            algorithm="RS256",
        )
        self.assertIsNone(self.verify(wrong_token))


class FileReferenceTests(unittest.TestCase):
    def test_accepts_numeric_resource_id_and_pluginfile_path(self):
        self.assertEqual(server.validate_file_ref("789"), "789")
        self.assertEqual(
            server.validate_file_ref("/pluginfile.php/123/mod_resource/content/1/worksheet.pdf"),
            "/pluginfile.php/123/mod_resource/content/1/worksheet.pdf",
        )
        self.assertEqual(
            server.validate_file_ref("/pluginfile.php/123/mod_label/intro/image%20one.png"),
            "/pluginfile.php/123/mod_label/intro/image%20one.png",
        )
        self.assertEqual(
            server.validate_file_ref("/pluginfile.php/123/mod_resource/content/1/Lösung (2026).pdf"),
            "/pluginfile.php/123/mod_resource/content/1/L%C3%B6sung%20(2026).pdf",
        )

    def test_rejects_non_moodle_or_ambiguous_file_references(self):
        for value in (
            "0",
            "../secret",
            "https://evil.example/file.pdf",
            "//evil.example/file.pdf",
            "/mod/resource/view.php?id=123",
            "/pluginfile.php/123/mod_resource/content/1/../secret.pdf",
            "/pluginfile.php/123/mod_resource/content/1/%2fsecret.pdf",
            "/pluginfile.php/123/mod_resource/content/1/file.pdf?token=secret",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    server.validate_file_ref(value)

    def test_text_pages_roundtrip_multibyte_and_control_characters(self):
        source = ("😀\x01" * 22000) + "end"
        offset = 0
        while offset < len(source):
            result = text_page(source, offset)
            if result.startswith("[Continue"):
                header, result = result.split("\n", 1)
                self.assertIn(f"offset={offset + len(result)}", header)
            self.assertTrue(result)
            self.assertEqual(result, source[offset:offset + len(result)])
            self.assertLess(len(json.dumps(result, ensure_ascii=False).encode()), MAX_RESULT_BYTES)
            offset += len(result)


class ProtectedMCPAppTests(unittest.TestCase):
    def setUp(self):
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.public_key = self.private_key.public_key()
        config = server.ServerConfig(
            public_url="https://moodle-mcp.example.net/mcp",
            issuer="https://login.example.net",
            jwks_url="https://login.example.net/tenant/keys",
            owner_subject="student-123",
            port=8000,
            allowed_hosts=["moodle-mcp.example.net"],
            allowed_origins=["https://moodle-mcp.example.net"],
        )
        self.config = config

    def make_token(self, scopes="moodle:read"):
        now = dt.datetime.now(dt.timezone.utc)
        return jwt.encode(
            {
                "iss": self.config.issuer,
                "aud": self.config.public_url,
                "sub": self.config.owner_subject,
                "iat": now,
                "exp": now + dt.timedelta(minutes=5),
                "scope": scopes,
                "client_id": "test-client",
            },
            self.private_key,
            algorithm="RS256",
            headers={"kid": "test-key"},
        )

    def make_verifier(self):
        return server.JWTTokenVerifier(
            issuer=self.config.issuer,
            jwks_url=self.config.jwks_url,
            audience=self.config.public_url,
            owner_subject=self.config.owner_subject,
            jwks_client=FakeJWKClient(self.public_key),
        )

    def test_publishes_exact_prm_and_rejects_unauthenticated_mcp_calls(self):
        app = server.build_server(self.config, moodle=FakeMoodle()).streamable_http_app()

        async def fetch():
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://moodle-mcp.example.net",
            ) as client:
                metadata = await client.get("/.well-known/oauth-protected-resource/mcp")
                mcp_response = await client.post("/mcp", json={"jsonrpc": "2.0"})
                return metadata, mcp_response

        metadata, mcp_response = asyncio.run(fetch())

        self.assertEqual(metadata.status_code, 200)
        document = metadata.json()
        self.assertEqual(document["resource"], self.config.public_url)
        self.assertEqual(document["authorization_servers"], [self.config.issuer])
        self.assertEqual(document["scopes_supported"], ["moodle:read", "webuntis:read"])
        self.assertEqual(mcp_response.status_code, 401)
        self.assertIn("resource_metadata=", mcp_response.headers["www-authenticate"])

    def test_rejects_unknown_host_and_browser_origin(self):
        app = server.build_server(self.config, moodle=FakeMoodle()).streamable_http_app()

        async def fetch():
            async with AsyncClient(transport=ASGITransport(app=app), base_url="https://unknown.example") as client:
                wrong_host = await client.get("/.well-known/oauth-protected-resource/mcp")
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="https://moodle-mcp.example.net",
            ) as client:
                wrong_origin = await client.get(
                    "/.well-known/oauth-protected-resource/mcp",
                    headers={"Origin": "https://attacker.example"},
                )
            return wrong_host, wrong_origin

        wrong_host, wrong_origin = asyncio.run(fetch())

        self.assertEqual(wrong_host.status_code, 421)
        self.assertEqual(wrong_origin.status_code, 403)

    def test_parallel_signed_tool_calls_share_one_session_until_shutdown(self):
        lifecycle = {"created": 0, "closed": 0, "calls": []}

        class CountingSession:
            def file_url(self, file_ref):
                return f"https://school.example/mod/resource/view.php?id={file_ref}"

            async def file(self, file_ref):
                lifecycle["calls"].append(("file", file_ref))
                return "sheet.pdf", "application/pdf", b"%PDF"

            async def close(self):
                lifecycle["closed"] += 1

        class CountingMoodle(FakeMoodle):
            def __init__(self, session):
                self.session = session

            async def list_courses(self):
                lifecycle["calls"].append(("list_courses", None))
                await asyncio.sleep(0.01)
                return "# Courses"

            async def read_course(self, course_id):
                lifecycle["calls"].append(("read_course", course_id))
                await asyncio.sleep(0.01)
                return f"# Course {course_id}"

        def create_session():
            lifecycle["created"] += 1
            return CountingSession()

        verifier = self.make_verifier()
        with patch.object(server, "JWTTokenVerifier", return_value=verifier):
            mcp = server.build_server(
                self.config,
                session_factory=create_session,
                moodle_factory=CountingMoodle,
            )
        app = mcp.streamable_http_app()
        headers = {
            "Authorization": f"Bearer {self.make_token()}",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-11-25",
        }

        async def fetch_tools():
            async with app.router.lifespan_context(app):
                async with AsyncClient(
                    transport=ASGITransport(app=app),
                    base_url="https://moodle-mcp.example.net",
                ) as client:
                    requests = [
                        client.post(
                            "/mcp",
                            headers=headers,
                            json={
                                "jsonrpc": "2.0",
                                "id": 1,
                                "method": "tools/call",
                                "params": {"name": "list_courses", "arguments": {}},
                            },
                        ),
                        client.post(
                            "/mcp",
                            headers=headers,
                            json={
                                "jsonrpc": "2.0",
                                "id": 2,
                                "method": "tools/call",
                                "params": {"name": "read_course", "arguments": {"course_id": 321}},
                            },
                        ),
                        client.post(
                            "/mcp",
                            headers=headers,
                            json={
                                "jsonrpc": "2.0",
                                "id": 3,
                                "method": "tools/call",
                                "params": {"name": "download_file", "arguments": {"file_ref": "81"}},
                            },
                        ),
                    ]
                    return await asyncio.gather(*requests)

        responses = asyncio.run(fetch_tools())

        self.assertTrue(all(response.status_code == 200 for response in responses), [r.text for r in responses])
        results = [response.json()["result"] for response in responses]
        self.assertIn("# Courses", results[0]["content"][0]["text"])
        self.assertIn("# Course 321", results[1]["content"][0]["text"])
        self.assertEqual(len(results[2]["content"]), 1)
        self.assertIn("https://school.example/mod/resource/view.php?id=81", results[2]["content"][0]["text"])
        self.assertNotIn("structuredContent", results[0])
        self.assertEqual(lifecycle["created"], 1)
        self.assertEqual(lifecycle["calls"].count(("file", "81")), 0)
        self.assertEqual(lifecycle["closed"], 1)

    def test_provider_scopes_limit_tools_and_share_one_webuntis_client(self):
        lifecycle = {"client_created": 0, "client_closed": 0, "service_created": 0, "calls": []}

        class CountingClient:
            async def close(self):
                lifecycle["client_closed"] += 1

        class CountingUntis(FakeUntis):
            def __init__(self, client):
                self.client = client
                lifecycle["service_created"] += 1

            async def read_timetable(self, start_date=None, end_date=None, changes_only=False):
                lifecycle["calls"].append(("read_timetable", start_date, end_date, changes_only))
                return "# Timetable"

            async def list_exams(self, start_date=None, end_date=None):
                lifecycle["calls"].append(("list_exams", start_date, end_date))
                return "# Exams"

            async def list_homework(self, start_date=None, end_date=None, open_only=False):
                lifecycle["calls"].append(("list_homework", start_date, end_date, open_only))
                return "# Homework"

        def create_client():
            lifecycle["client_created"] += 1
            return CountingClient()

        verifier = self.make_verifier()
        with patch.object(server, "JWTTokenVerifier", return_value=verifier):
            mcp = server.build_server(
                self.config,
                moodle=FakeMoodle(),
                untis_client_factory=create_client,
                untis_factory=CountingUntis,
            )
        app = mcp.streamable_http_app()

        async def fetch_tools():
            async with app.router.lifespan_context(app):
                async with AsyncClient(
                    transport=ASGITransport(app=app),
                    base_url="https://moodle-mcp.example.net",
                ) as client:
                    request_id = 0

                    async def call(tool, arguments, scopes):
                        nonlocal request_id
                        request_id += 1
                        response = await client.post(
                            "/mcp",
                            headers={
                                "Authorization": f"Bearer {self.make_token(scopes)}",
                                "Accept": "application/json, text/event-stream",
                                "MCP-Protocol-Version": "2025-11-25",
                            },
                            json={
                                "jsonrpc": "2.0",
                                "id": request_id,
                                "method": "tools/call",
                                "params": {"name": tool, "arguments": arguments},
                            },
                        )
                        self.assertEqual(response.status_code, 200, response.text)
                        return response.json()["result"]

                    results = [
                        await call(
                            "read_timetable",
                            {"start_date": "2037-11-24", "end_date": "2037-11-30", "changes_only": True},
                            "webuntis:read",
                        ),
                        await call(
                            "list_exams",
                            {"start_date": "2037-12-01", "end_date": "2037-12-30"},
                            "webuntis:read",
                        ),
                        await call(
                            "list_homework",
                            {"start_date": "2037-11-23", "end_date": "2037-11-29", "open_only": True},
                            "webuntis:read",
                        ),
                        await call("list_courses", {}, "webuntis:read"),
                        await call("read_timetable", {}, "moodle:read"),
                        await call("read_timetable", {}, "moodle:read webuntis:read"),
                        await call("list_courses", {}, "moodle:read webuntis:read"),
                        await call("list_messages", {}, "moodle:read"),
                        await call("read_message", {"message_id": 1}, "moodle:read"),
                        await call("read_class_register", {}, "moodle:read"),
                    ]
                    return results

        results = asyncio.run(fetch_tools())

        self.assertIn("# Timetable", results[0]["content"][0]["text"])
        self.assertIn("# Exams", results[1]["content"][0]["text"])
        self.assertIn("# Homework", results[2]["content"][0]["text"])
        self.assertTrue(results[3]["isError"])
        self.assertTrue(results[4]["isError"])
        for denied, scope in [(results[3], "moodle:read"), (results[4], "webuntis:read")]:
            challenge, = denied["_meta"]["mcp/www_authenticate"]
            self.assertIn('resource_metadata="https://moodle-mcp.example.net/.well-known/oauth-protected-resource/mcp"', challenge)
            self.assertIn('error="insufficient_scope"', challenge)
            self.assertIn(f'scope="{scope}"', challenge)
        self.assertIn("# Timetable", results[5]["content"][0]["text"])
        self.assertIn("# Courses", results[6]["content"][0]["text"])
        for denied in results[7:]:
            self.assertTrue(denied["isError"])
            self.assertIn('scope="webuntis:read"', denied["_meta"]["mcp/www_authenticate"][0])
        self.assertEqual(lifecycle["client_created"], 1)
        self.assertEqual(lifecycle["service_created"], 1)
        self.assertEqual(lifecycle["client_closed"], 1)
        self.assertEqual(
            lifecycle["calls"],
            [
                ("read_timetable", "2037-11-24", "2037-11-30", True),
                ("list_exams", "2037-12-01", "2037-12-30"),
                ("list_homework", "2037-11-23", "2037-11-29", True),
                ("read_timetable", None, None, False),
            ],
        )

    def test_advertises_only_the_read_tools_and_hides_context_parameters(self):
        mcp = server.build_server(self.config, moodle=FakeMoodle())

        tools = asyncio.run(mcp.list_tools())
        tool_map = {tool.name: tool for tool in tools}

        self.assertEqual(
            set(tool_map),
            {
                "list_courses",
                "read_course",
                "read_section",
                "read_page",
                "read_assignment",
                "list_assignments",
                "download_file",
                "read_pdf",
                "read_timetable",
                "list_exams",
                "list_homework",
                "list_messages",
                "read_message",
                "read_class_register",
            },
        )
        self.assertEqual(set(tool_map["list_assignments"].inputSchema["properties"]), {"course_id", "offset"})
        self.assertEqual(
            set(tool_map["read_timetable"].inputSchema["properties"]),
            {"start_date", "end_date", "changes_only", "offset"},
        )
        self.assertEqual(set(tool_map["list_exams"].inputSchema["properties"]), {"start_date", "end_date", "offset"})
        self.assertEqual(
            set(tool_map["list_homework"].inputSchema["properties"]),
            {"start_date", "end_date", "open_only", "offset"},
        )
        for tool in tools:
            scope = "webuntis:read" if tool.name in {
                "read_timetable", "list_exams", "list_homework", "list_messages", "read_message", "read_class_register"
            } else "moodle:read"
            self.assertEqual(tool.meta["securitySchemes"], [{"type": "oauth2", "scopes": [scope]}])
        self.assertTrue(all(tool.annotations.readOnlyHint for tool in tools))
        self.assertIn("inbox", tool_map["list_homework"].description)
        self.assertIn("lesson notes", mcp.instructions)

    def test_final_limit_covers_structured_results_and_errors(self):
        app = server.build_server(self.config, moodle=FakeMoodle())
        large = "X" * (MAX_RESULT_BYTES * 2)
        for output in [server.CallToolResult(content=[], structuredContent={"unexpected": large}), ValueError(large)]:
            with patch.object(server.FastMCP, "call_tool", AsyncMock(side_effect=[output])):
                result = asyncio.run(app.call_tool("read_page", {}))
                self.assertTrue(result.isError)
                self.assertLess(len(result.model_dump_json().encode()), MAX_RESULT_BYTES)


if __name__ == "__main__":
    unittest.main()
