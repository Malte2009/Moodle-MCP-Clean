import tempfile
import unittest
from unittest.mock import patch

import httpx

from downloads import download
from session import MoodleError, Session


class CookieContext:
    async def cookies(self, url):
        host = httpx.URL(url).host
        if host == "school.example":
            return [{"name": "MoodleSession", "value": "private-cookie"}]
        return []


class DownloadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.environment = patch.dict(
            "os.environ",
            {
                "MOODLE_BASE_URL": "https://school.example/moodle",
                "MOODLE_STATE_DIR": self.directory.name,
                "MOODLE_MAX_FILE_BYTES": "128",
            },
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.session = Session()
        self.session._context = CookieContext()
        self.requests = []

    def client_for(self, handler):
        real_client = httpx.AsyncClient

        def create_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_client(*args, **kwargs)

        return patch("downloads.httpx.AsyncClient", side_effect=create_client)

    async def test_pluginfile_uses_only_matching_moodle_session_cookie(self):
        def handler(request):
            self.requests.append(request)
            return httpx.Response(
                200,
                headers={
                    "content-type": "application/pdf; charset=binary",
                    "content-disposition": "attachment; filename*=UTF-8''lecture%20notes.pdf",
                },
                content=b"%PDF-1.7",
            )

        with self.client_for(handler):
            result = await download(
                self.session,
                "/pluginfile.php/123/mod_resource/content/1/lecture.pdf",
            )

        self.assertEqual(result, ("lecture notes.pdf", "application/pdf", b"%PDF-1.7"))
        self.assertEqual(self.requests[0].headers["cookie"], "MoodleSession=private-cookie")
        self.assertEqual(self.requests[0].url.host, "school.example")

    async def test_resource_html_resolves_embedded_file_and_preserves_filename(self):
        def handler(request):
            self.requests.append(request)
            if request.url.path.endswith("/mod/resource/view.php"):
                return httpx.Response(
                    200,
                    headers={"content-type": "text/html; charset=utf-8"},
                    content=b'<main id="region-main"><object data="/moodle/pluginfile.php/123/mod_resource/content/1/sheet.pdf"></object></main>',
                )
            return httpx.Response(
                200,
                headers={
                    "content-type": "application/pdf",
                    "content-disposition": 'attachment; filename="sheet.pdf"',
                },
                content=b"PDF",
            )

        with self.client_for(handler):
            result = await download(self.session, "99")

        self.assertEqual(result, ("sheet.pdf", "application/pdf", b"PDF"))
        self.assertTrue(self.requests[0].url.path.endswith("/mod/resource/view.php"))
        self.assertEqual(
            self.requests[1].url.path,
            "/moodle/pluginfile.php/123/mod_resource/content/1/sheet.pdf",
        )
        self.assertTrue(self.requests[1].headers["referer"].endswith("/mod/resource/view.php?id=99"))

    async def test_resource_redirect_to_pluginfile_refreshes_cookie_scope(self):
        def handler(request):
            self.requests.append(request)
            if request.url.path.endswith("/mod/resource/view.php"):
                return httpx.Response(
                    303,
                    headers={"location": "/moodle/pluginfile.php/123/mod_resource/content/1/sheet.pdf"},
                )
            return httpx.Response(200, content=b"PDF", headers={"content-type": "application/pdf"})

        with self.client_for(handler):
            result = await download(self.session, "/mod/resource/view.php?id=99")

        self.assertEqual(result, ("sheet.pdf", "application/pdf", b"PDF"))
        self.assertEqual(self.requests[0].headers["cookie"], "MoodleSession=private-cookie")
        self.assertEqual(self.requests[1].headers["cookie"], "MoodleSession=private-cookie")

    async def test_expired_moodle_session_requires_login(self):
        def handler(request):
            return httpx.Response(
                302,
                headers={"location": "/moodle/login/index.php"},
            )

        with self.client_for(handler), self.assertRaises(MoodleError) as error:
            await download(self.session, "/pluginfile.php/123/mod_resource/content/1/file.pdf")

        self.assertEqual(error.exception.code, "moodle_login_required")

    async def test_configured_sso_redirect_is_login_required_and_never_receives_cookies(self):
        with patch.dict(
            "os.environ",
            {"MOODLE_SSO_ISSUER": "https://login.example/realms/students"},
        ):
            def handler(request):
                self.requests.append(request)
                return httpx.Response(
                    302,
                    headers={
                        "location": "https://login.example/realms/students/protocol/openid-connect/auth"
                    },
                )

            with self.client_for(handler), self.assertRaises(MoodleError) as error:
                await download(
                    self.session,
                    "/pluginfile.php/123/mod_resource/content/1/file.pdf",
                )

        self.assertEqual(error.exception.code, "moodle_login_required")
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0].url.host, "school.example")

    async def test_untrusted_redirect_is_rejected_before_following(self):
        def handler(request):
            self.requests.append(request)
            return httpx.Response(302, headers={"location": "https://attacker.example/collect"})

        with self.client_for(handler), self.assertRaises(MoodleError) as error:
            await download(self.session, "/pluginfile.php/123/mod_resource/content/1/file.pdf")

        self.assertEqual(error.exception.code, "moodle_download_failed")
        self.assertEqual(len(self.requests), 1)

    async def test_configured_size_limit_applies_while_streaming(self):
        def handler(request):
            return httpx.Response(
                200,
                headers={"content-type": "application/octet-stream"},
                content=b"x" * 129,
            )

        with self.client_for(handler), self.assertRaises(MoodleError) as error:
            await download(self.session, "/pluginfile.php/123/file.bin")

        self.assertEqual(error.exception.code, "moodle_file_too_large")

    async def test_html_pluginfile_can_be_downloaded_as_a_file(self):
        data = b'<h1>Web page</h1><form><input type="password" name="password"></form>'

        def handler(request):
            return httpx.Response(
                200,
                headers={"content-type": "text/html"},
                content=data,
            )

        with self.client_for(handler):
            result = await download(
                self.session,
                "/pluginfile.php/123/mod_resource/content/1/index.html",
            )

        self.assertEqual(result, ("index.html", "text/html", data))

    async def test_image_resource_downloads_its_actual_image(self):
        def handler(request):
            self.requests.append(request)
            if request.url.path.endswith("/mod/resource/view.php"):
                return httpx.Response(
                    200,
                    headers={"content-type": "text/html"},
                    content=b'<main id="region-main"><img class="resourceimage" src="/moodle/pluginfile.php/123/mod_resource/content/1/diagram.png"></main>',
                )
            return httpx.Response(
                200,
                headers={"content-type": "image/png"},
                content=b"PNG",
            )

        with self.client_for(handler):
            result = await download(self.session, "99")

        self.assertEqual(result, ("diagram.png", "image/png", b"PNG"))
        self.assertEqual(self.requests[1].url.path, "/moodle/pluginfile.php/123/mod_resource/content/1/diagram.png")

    async def test_forbidden_file_is_not_reported_as_an_expired_session(self):
        def handler(request):
            return httpx.Response(403)

        with self.client_for(handler), self.assertRaises(MoodleError) as error:
            await download(self.session, "/pluginfile.php/123/file.pdf")

        self.assertEqual(error.exception.code, "moodle_access_denied")


if __name__ == "__main__":
    unittest.main()
