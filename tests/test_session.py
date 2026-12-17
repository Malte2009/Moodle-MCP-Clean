import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

from session import InterruptedLogin, MoodleError, Session


class SessionValidationTests(unittest.TestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {
            "MOODLE_BASE_URL": "https://school.example/moodle",
            "MOODLE_STATE_DIR": tempfile.mkdtemp(),
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.session = Session()

    def test_read_url_keeps_the_configured_site_and_installation_path(self):
        self.assertEqual(
            self.session._read_url("/course/view.php?id=321&section=8"),
            "https://school.example/moodle/course/view.php?id=321&section=8",
        )

    def test_read_url_rejects_mutations_and_foreign_destinations(self):
        for path in (
            "https://evil.example/course/view.php?id=1",
            "//evil.example/course/view.php?id=1",
            "/course/view.php?id=1&sesskey=secret",
            "/mod/assign/view.php?id=3&action=editsubmission",
            "/mod/assign/view.php?id=3&action=submit",
            "/login/logout.php?sesskey=secret",
            "/course/view.php?id=1&id=2",
            "/course/view.php?id=-1",
            "/course/view.php?id=1%26action%3Ddelete",
            "/course/../admin/index.php",
            "/course/%2e%2e/admin/index.php",
            "/course\\view.php?id=1",
        ):
            with self.subTest(path=path), self.assertRaises(MoodleError):
                self.session._read_url(path)

    def test_file_url_rejects_webservice_and_private_path_tricks(self):
        self.assertEqual(
            self.session._file_url("/pluginfile.php/123/mod_resource/content/1/slides.pdf"),
            "https://school.example/moodle/pluginfile.php/123/mod_resource/content/1/slides.pdf",
        )
        for path in (
            "/webservice/pluginfile.php/123/file.pdf?token=secret",
            "/pluginfile.php/../../admin/index.php",
            "/pluginfile.php/123/file.pdf?token=secret",
            "/pluginfile.php/123/file.pdf?forcedownload=1&sesskey=secret",
            "/pluginfile.php/123/file.pdf?forcedownload=1&forcedownload=0",
        ):
            with self.subTest(path=path), self.assertRaises(MoodleError):
                self.session._file_url(path)

    def test_base_url_requires_https_without_embedded_secrets(self):
        for base in ("http://school.example", "https://user:pass@school.example", "https://school.example/?token=a"):
            with self.subTest(base=base), patch.dict(os.environ, {"MOODLE_BASE_URL": base}):
                with self.assertRaises(ValueError):
                    Session()

    def test_login_test_session_redirect_accepts_numeric_user_id_only_during_login(self):
        request = SimpleNamespace(
            url="https://school.example/moodle/login/index.php?testsession=14823",
            method="GET", resource_type="document",
        )
        self.assertFalse(self.session._request_allowed(request))
        self.session._login_in_progress = True
        self.assertTrue(self.session._request_allowed(request))
        request.url += "&sesskey=secret"
        self.assertFalse(self.session._request_allowed(request))

    def test_sso_credentials_only_go_to_the_pinned_realm_login_action(self):
        with patch.dict(os.environ, {
            "MOODLE_SSO_ISSUER": "https://identity.example/realms/school",
            "MOODLE_USERNAME": "student", "MOODLE_PASSWORD": "top-secret",
        }):
            session = Session()
        session._login_in_progress = True
        request = SimpleNamespace(
            url="https://identity.example/realms/school/login-actions/authenticate?execution=a",
            method="POST", post_data="username=student&password=top-secret", resource_type="document",
        )
        self.assertTrue(session._request_allowed(request))
        for url in (
            "https://identity.example/realms/other/login-actions/authenticate",
            "https://identity.example.evil/realms/school/login-actions/authenticate",
            "https://identity.example/realms/school/account",
            "http://identity.example/realms/school/login-actions/authenticate",
        ):
            request.url = url
            self.assertFalse(session._request_allowed(request))

    def test_static_path_info_can_load_without_allowing_theme_mutation_pages(self):
        for path in (
            "/lib/requirejs.php/123/core/first.js",
            "/theme/javascript.php/boost/123/footer",
            "/lib/javascript-static.js",
            "/lib/requirejs/require.min.js",
        ):
            request = SimpleNamespace(url="https://school.example/moodle" + path, method="GET", resource_type="script")
            self.assertTrue(self.session._request_allowed(request))
        request.url = "https://school.example/moodle/theme/boost/settings.php?action=delete"
        self.assertFalse(self.session._request_allowed(request))

    def test_overview_can_load_its_icon_map_in_a_read_only_batch(self):
        for methods, expected in [
            (["core_output_load_fontawesome_icon_system_map"], True),
            (["core_output_load_fontawesome_icon_system_map", "unrelated_method"], False),
        ]:
            query = urlencode({"args": json.dumps([{"methodname": name} for name in methods])})
            request = SimpleNamespace(url=self.session.base_url + "/lib/ajax/service-nologin.php?" + query,
                                      method="GET", resource_type="xhr")
            self.assertEqual(self.session._request_allowed(request), expected)

    def test_corrupt_session_state_allows_a_fresh_login(self):
        self.session._state_file.write_text("{broken-json", encoding="utf-8")
        self.assertIsNone(self.session._load_state())
        self.session._state_file.write_text('{"cookies": "invalid", "origins": []}', encoding="utf-8")
        self.assertIsNone(self.session._load_state())


class SessionRenewalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.environment = patch.dict(os.environ, {
            "MOODLE_BASE_URL": "https://school.example",
            "MOODLE_STATE_DIR": self.directory.name,
            "MOODLE_USERNAME": "student",
            "MOODLE_PASSWORD": "top-secret",
        })
        self.environment.start()
        self.addCleanup(self.environment.stop)

    async def test_simultaneous_expired_reads_share_a_single_login(self):
        class ExpiredBrowserSession(Session):
            logged_in = False
            attempts = 0

            async def _start(self):
                pass

            async def _navigate(self, url):
                if not self.logged_in:
                    raise MoodleError("moodle_login_required", "Sign in.")
                return "<main>Course material</main>"

            async def _login(self):
                self.attempts += 1
                await asyncio.sleep(0.01)
                self.logged_in = True

        session = ExpiredBrowserSession()
        results = await asyncio.gather(*(session.html("/course/view.php?id=1") for _ in range(4)))
        self.assertEqual(results, ["<main>Course material</main>"] * 4)
        self.assertEqual(session.attempts, 1)

    async def test_interrupted_login_retries_once_after_cooldown(self):
        for recovered in (True, False):
            session = Session()
            expired = MoodleError("moodle_login_required", "Expired")
            interrupted = InterruptedLogin("moodle_login_required", "Blocked")
            read = AsyncMock(side_effect=[expired, expired, "Course"])
            login = AsyncMock(side_effect=[interrupted, None if recovered else interrupted])
            with patch.object(session, "_login", login), patch("session.monotonic") as clock:
                for now in (0, 299):
                    clock.return_value = now
                    with self.assertRaises(MoodleError) as result:
                        await session._read_with_renewal(read)
                    self.assertEqual(result.exception.code, "moodle_login_interrupted")
                self.assertEqual(login.await_count, 1)
                clock.return_value = 300
                if recovered:
                    self.assertEqual(await session._read_with_renewal(read), "Course")
                    self.assertIsNone(session._login_retry_at)
                else:
                    for now in (300, 900):
                        clock.return_value = now
                        with self.assertRaises(InterruptedLogin):
                            await session._read_with_renewal(read)
                self.assertEqual(login.await_count, 2)

    async def test_rejected_password_latches_until_service_restart(self):
        class RejectedBrowserSession(Session):
            attempts = 0

            async def _start(self):
                pass

            async def _navigate(self, url):
                raise MoodleError("moodle_login_required", "Sign in.")

            async def _login(self):
                self.attempts += 1
                raise MoodleError("moodle_login_required", "Use manual login.")

        session = RejectedBrowserSession()
        for _ in range(3):
            with self.assertRaises(MoodleError) as result:
                await session.html("/course/view.php?id=1")
            self.assertNotIn("top-secret", str(result.exception))
        self.assertEqual(session.attempts, 1)

    async def test_failed_item_after_successful_login_does_not_block_the_next_course(self):
        session = Session()
        expired = MoodleError("moodle_login_required", "Sign in.")
        operation = AsyncMock(side_effect=expired)
        with patch.object(session, "_login", new_callable=AsyncMock) as login:
            with self.assertRaises(MoodleError):
                await session._read_with_renewal(operation)
            course = AsyncMock(return_value="Course contents")
            self.assertEqual(await session._read_with_renewal(course), "Course contents")
            login.assert_awaited_once()

    async def test_assignment_index_follows_only_same_course_assignment_overview(self):
        session = Session()
        start = session.base_url + "/mod/assign/index.php?id=42"
        for target, allowed in [
            ("/course/overview.php?expand%5B%5D=assign&id=42", True),
            ("/course/overview.php?id=43&expand[]=assign", False),
            ("/course/overview.php?id=42&expand[]=assign&action=edit", False),
            ("https://elsewhere.example/course/overview.php?id=42&expand[]=assign", False),
        ]:
            with self.subTest(target=target):
                redirect = SimpleNamespace(status=303, headers={"location": target}, dispose=AsyncMock())
                html = '<a href="/login/logout.php">Log out</a><main>Assignments</main>'
                page = SimpleNamespace(status=200, text=AsyncMock(return_value=html), dispose=AsyncMock())
                get = AsyncMock(side_effect=[redirect, page])
                session._context = SimpleNamespace(request=SimpleNamespace(get=get))
                if allowed:
                    self.assertEqual(await session._assignment_html(start), html)
                    get.assert_awaited_with(session.base_url + target, max_redirects=0)
                    page.dispose.assert_awaited_once()
                else:
                    with self.assertRaises(MoodleError) as error:
                        await session._assignment_html(start)
                    self.assertEqual(error.exception.code, "moodle_read_failed")
                    get.assert_awaited_once_with(start, max_redirects=0)
                redirect.dispose.assert_awaited_once()

    async def test_bad_paths_are_rejected_before_browser_start(self):
        session = Session()
        with self.assertRaises(MoodleError):
            await session.html("/mod/assign/view.php?id=9&action=submit")
        self.assertIsNone(session._browser)

    async def test_response_disposal_tolerates_a_closed_browser_context(self):
        from playwright.async_api import Error

        class Response:
            status = 200
            headers = {}

            async def dispose(self):
                raise Error("Target page, context or browser has been closed")

        class Route:
            request = SimpleNamespace(
                url="https://school.example/course/view.php?id=1",
                method="GET", resource_type="document",
            )

            async def fetch(self, **options):
                return Response()

            async def fulfill(self, **options):
                pass

        await Session()._route(Route())


if __name__ == "__main__":
    unittest.main()
