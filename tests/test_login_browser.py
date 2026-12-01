"""Exercise Moodle login and renewal in Chromium against a local HTTPS fixture."""

import asyncio
import ipaddress
import os
import ssl
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from playwright.async_api._generated import BrowserType

from session import MoodleError, Session
from content import Moodle


class OfflineMoodle:
    """Serve a minimal Moodle and Keycloak login flow on loopback only."""

    def __init__(self, state_directory):
        self.state_directory = Path(state_directory)
        self.valid_sessions = set()
        self.login_posts = 0
        self.accepted_logins = 0
        self.requests = []
        self.expire_next_course_read = False
        self.idp_form_action_host = None
        self.form_post_destination = None
        self.idp_redirect_host = None
        self.moodle_redirect_host = None
        self.untrusted_requests = 0
        self.servers = []
        self.threads = []
        self._certificate, self._key = self._create_certificate()
        self.moodle_server = self._start_server("moodle")
        self.idp_server = self._start_server("idp")
        self.untrusted_server = self._start_server("untrusted")
        self.moodle_url = f"https://127.0.0.1:{self.moodle_server.server_port}/moodle"
        self.issuer_url = f"https://127.0.0.1:{self.idp_server.server_port}/realms/demo-school"

    def _create_certificate(self):
        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
        now = datetime.now(timezone.utc)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(private_key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
                critical=False,
            )
            .sign(private_key, hashes.SHA256())
        )
        certificate_path = self.state_directory / "fixture-cert.pem"
        key_path = self.state_directory / "fixture-key.pem"
        certificate_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(
            private_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )
        return certificate_path, key_path

    def _start_server(self, role):
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, _format, *args):
                return

            def _send(self, status, body=b"", headers=None):
                self.send_response(status)
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def do_GET(self):
                fixture.requests.append((role, "GET", self.path))
                if role == "untrusted":
                    fixture.untrusted_requests += 1
                    self._send(200, b"Untrusted page")
                    return
                if role == "moodle":
                    self._handle_moodle_get()
                    return
                self._handle_idp_get()

            def do_POST(self):
                fixture.requests.append((role, "POST", self.path))
                if role == "moodle" and self.path == "/moodle/auth/oidc/":
                    fields = parse_qs(self._read_body().decode())
                    if fields == {"iss": [fixture.issuer_url], "state": ["fixture-state"], "code": ["fixture-code"]}:
                        self._handle_moodle_get()
                    else:
                        self._send(400)
                    return
                if role == "untrusted":
                    fixture.untrusted_requests += 1
                    self._read_body()
                    self._send(200, b"Untrusted POST received")
                    return
                if role != "idp":
                    self._read_body()
                    self._send(404)
                    return
                values = parse_qs(self._read_body().decode("utf-8"), keep_blank_values=True)
                fixture.login_posts += 1
                if values.get("username") == ["student"] and values.get("password") == ["fixture-correct-password"]:
                    fixture.accepted_logins += 1
                    if fixture.form_post_destination:
                        page = f"""<form action="{fixture.form_post_destination}" method="post">
                          <input type="hidden" name="iss" value="{fixture.issuer_url}">
                          <input type="hidden" name="code" value="fixture-code">
                          <input type="hidden" name="state" value="fixture-state">
                          <noscript><input type="submit" name="continue"></noscript></form>"""
                        self._send(200, page.encode(), {"Content-Type": "text/html; charset=utf-8"})
                        return
                    callback = (
                        f"{fixture.moodle_url}/auth/oidc/?code=approved-"
                        f"{fixture.accepted_logins}"
                    )
                    self._send(302, headers={"Location": callback})
                else:
                    self._send(200, fixture._login_form(error="Invalid login").encode())

            def _read_body(self):
                size = int(self.headers.get("Content-Length", "0"))
                return self.rfile.read(size)

            def _handle_moodle_get(self):
                path = urlsplit(self.path).path
                if path == "/moodle/login/index.php":
                    if fixture.moodle_redirect_host:
                        self._send(302, headers={"Location": fixture.moodle_redirect_host})
                    else:
                        auth_url = fixture.issuer_url + "/protocol/openid-connect/auth?" + urlencode(
                            {"client_id": "moodle", "redirect_uri": fixture.moodle_url + "/auth/oidc/"}
                        )
                        self._send(302, headers={"Location": auth_url})
                    return

                if path == "/moodle/auth/oidc/":
                    session_id = f"fixture-session-{fixture.accepted_logins}"
                    fixture.valid_sessions.add(session_id)
                    self._send(
                        302,
                        headers={
                            "Location": fixture.moodle_url + "/my/",
                            "Set-Cookie": f"MoodleSession={session_id}; Path=/moodle; Secure; HttpOnly; SameSite=Lax",
                        },
                    )
                    return

                session_id = self._cookie_session()
                if path == "/moodle/mod/page/view.php" and session_id in fixture.valid_sessions:
                    self._send(200, f"""<html><body>
                        <a href="/moodle/login/logout.php">Log out</a>
                        <h1>Electric field</h1><main><div class="generalbox"><div class="no-overflow">
                        <iframe title="Lecture" src="{fixture.untrusted_url}"></iframe>
                        </div></div></main></body></html>""".encode())
                    return
                if path == "/moodle/my/":
                    if session_id not in fixture.valid_sessions:
                        self._send(302, headers={"Location": fixture.moodle_url + "/login/index.php"})
                        return
                    self._send(200, fixture._dashboard().encode())
                    return

                if path == "/moodle/course/view.php":
                    if fixture.expire_next_course_read:
                        fixture.expire_next_course_read = False
                        fixture.valid_sessions.clear()
                    if session_id not in fixture.valid_sessions:
                        self._send(302, headers={"Location": fixture.moodle_url + "/login/index.php"})
                        return
                    self._send(200, fixture._course().encode())
                    return

                if path == "/moodle/login/logout.php":
                    self._send(404)
                    return
                self._send(404, b"Fixture has no such Moodle page")

            def _handle_idp_get(self):
                if urlsplit(self.path).path.endswith("/protocol/openid-connect/auth"):
                    if fixture.idp_redirect_host:
                        self._send(302, headers={"Location": fixture.idp_redirect_host})
                        return
                    if fixture.idp_form_action_host:
                        action = fixture.idp_form_action_host
                    else:
                        action = fixture.issuer_url + "/login-actions/authenticate?execution=fixture"
                    self._send(200, fixture._login_form(action=action).encode())
                    return
                self._send(404, b"Fixture has no such identity page")

            def _cookie_session(self):
                for value in self.headers.get_all("Cookie", []):
                    for pair in value.split(";"):
                        name, _, content = pair.strip().partition("=")
                        if name == "MoodleSession":
                            return content
                return ""

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(self._certificate, self._key)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        server.fixture_role = role
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.servers.append(server)
        self.threads.append(thread)
        return server

    def _login_form(self, action=None, error=""):
        if action is None:
            action = self.issuer_url + "/login-actions/authenticate?execution=fixture"
        return f"""<!doctype html>
        <html><body><div class='loginerrors'>{error}</div>
          <form action='{action}' method='post'>
            <label for='username'>Username</label><input id='username' name='username'>
            <label for='password'>Password</label><input id='password' name='password' type='password'>
            <button type='submit'>Sign in</button>
          </form></body></html>"""

    def _dashboard(self):
        return """<!doctype html><html><body><main>
          <a href='/moodle/login/logout.php?sesskey=fixture'>Log out</a>
          <h1>My courses</h1></main></body></html>"""

    def _course(self):
        return """<!doctype html><html><body><main>
          <a href='/moodle/login/logout.php?sesskey=fixture'>Log out</a>
          <h1>Mathematics</h1><section><h2>Linear Algebra</h2>
          <p>Read the worksheet before class.</p></section>
          </main></body></html>"""

    @property
    def untrusted_url(self):
        return f"https://127.0.0.1:{self.untrusted_server.server_port}/steal"

    def close(self):
        for server in self.servers:
            server.shutdown()
            server.server_close()
        for thread in self.threads:
            thread.join(timeout=2)


class BrowserLoginFlowTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.state_directory = tempfile.TemporaryDirectory()
        self.addAsyncCleanup(self.state_directory.cleanup)
        self.fixture = OfflineMoodle(self.state_directory.name)
        self.addCleanup(self.fixture.close)
        self.environment = patch.dict(
            os.environ,
            {
                "MOODLE_BASE_URL": self.fixture.moodle_url,
                "MOODLE_SSO_ISSUER": self.fixture.issuer_url,
                "MOODLE_USERNAME": "student",
                "MOODLE_PASSWORD": "fixture-correct-password",
                "MOODLE_STATE_DIR": str(Path(self.state_directory.name) / "session-state"),
                "NODE_EXTRA_CA_CERTS": str(self.fixture._certificate),
            },
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.launch_patch = patch.object(BrowserType, "launch", self.launch_ignoring_test_certificate())
        self.launch_patch.start()
        self.addCleanup(self.launch_patch.stop)

    @staticmethod
    def launch_ignoring_test_certificate():
        original_launch = BrowserType.launch

        async def launch(browser_type, **options):
            options["args"] = [*options.get("args", ()), "--ignore-certificate-errors"]
            return await original_launch(browser_type, **options)

        return launch

    def create_session(self):
        session = Session()
        self.addAsyncCleanup(session.close)
        return session

    async def test_first_course_read_signs_in_through_the_pinned_issuer(self):
        session = self.create_session()

        html = await session.html("/course/view.php?id=321")

        self.assertEqual(self.fixture.login_posts, 1)
        self.assertEqual(self.fixture.accepted_logins, 1)
        self.assertEqual(self.fixture.untrusted_requests, 0, self.fixture.requests)
        self.assertIn("Mathematics", html)
        self.assertIn("Linear Algebra", html)
        self.assertIn("Read the worksheet before class.", html)

    async def test_expired_session_renews_once_for_concurrent_course_reads(self):
        session = self.create_session()
        await session.html("/course/view.php?id=321")
        self.fixture.form_post_destination = self.fixture.moodle_url + "/auth/oidc/"
        self.fixture.expire_next_course_read = True

        pages = await asyncio.gather(
            *(session.html("/course/view.php?id=321") for _ in range(4))
        )

        self.assertEqual(self.fixture.login_posts, 2)
        self.assertTrue(all("Linear Algebra" in page for page in pages))
        self.assertIn(("moodle", "POST", "/moodle/auth/oidc/"), self.fixture.requests)

    async def test_form_post_grant_only_goes_to_moodle_callback(self):
        self.fixture.form_post_destination = self.fixture.untrusted_url
        session = self.create_session()
        with self.assertRaises(MoodleError):
            await session.html("/course/view.php?id=321")
        self.assertEqual(self.fixture.accepted_logins, 1)
        self.assertEqual(self.fixture.untrusted_requests, 0)

    async def test_wrong_password_is_not_retried_after_first_rejection(self):
        with patch.dict(os.environ, {"MOODLE_PASSWORD": "fixture-wrong-password"}):
            session = self.create_session()
            for _ in range(2):
                with self.assertRaises(MoodleError) as error:
                    await session.html("/course/view.php?id=321")
                self.assertNotIn("fixture-wrong-password", str(error.exception))

        self.assertEqual(self.fixture.login_posts, 1)
        self.assertEqual(self.fixture.accepted_logins, 0)

    async def test_embedded_video_returns_link_without_contacting_host_or_renewing_login(self):
        session = self.create_session()
        await session.html("/course/view.php?id=321")
        result = await Moodle(session).read_page(123)
        self.assertIn(f"[Lecture]({self.fixture.untrusted_url})", result)
        self.assertEqual(self.fixture.login_posts, 1)
        self.assertEqual(self.fixture.untrusted_requests, 0)
        self.assertFalse(session._blocked_navigation.is_set())

    async def test_saved_browser_session_is_reused_after_service_restart(self):
        first = self.create_session()
        await first.html("/course/view.php?id=321")
        await first.close()

        second = self.create_session()
        html = await second.html("/course/view.php?id=321")

        self.assertEqual(self.fixture.login_posts, 1)
        self.assertIn("Mathematics", html)

    async def test_password_is_not_sent_to_an_untrusted_form_origin(self):
        self.fixture.idp_form_action_host = self.fixture.untrusted_url
        session = self.create_session()

        with self.assertRaises(MoodleError):
            await session.html("/course/view.php?id=321")

        self.assertEqual(self.fixture.login_posts, 0)
        self.assertEqual(self.fixture.untrusted_requests, 0)

    async def test_redirect_to_untrusted_origin_is_blocked_before_request(self):
        self.fixture.moodle_redirect_host = self.fixture.untrusted_url
        session = self.create_session()

        with self.assertRaises(MoodleError):
            await session.html("/course/view.php?id=321")

        self.assertEqual(self.fixture.untrusted_requests, 0, self.fixture.requests)
        self.assertEqual(self.fixture.login_posts, 0)

    async def test_second_redirect_from_trusted_issuer_to_untrusted_origin_is_blocked(self):
        self.fixture.idp_redirect_host = self.fixture.untrusted_url
        session = self.create_session()

        with self.assertRaises(MoodleError):
            await session.html("/course/view.php?id=321")

        self.assertEqual(self.fixture.untrusted_requests, 0, self.fixture.requests)
        self.assertEqual(self.fixture.login_posts, 0)


if __name__ == "__main__":
    unittest.main()
