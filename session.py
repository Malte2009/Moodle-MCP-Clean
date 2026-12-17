"""Private Moodle browser session and read-only network boundary."""

import asyncio
import json
import os
import re
from time import monotonic
from pathlib import Path
from types import SimpleNamespace
from html import escape
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit, urlunsplit


class MoodleError(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(f"{code}: {message}")


class InterruptedLogin(MoodleError):
    """The browser stopped before Moodle confirmed or rejected the login."""


class Session:
    def __init__(self):
        base = os.environ.get("MOODLE_BASE_URL", "").rstrip("/")
        parts = urlsplit(base)
        if (parts.scheme != "https" or not parts.hostname or parts.username or
                parts.password or parts.query or parts.fragment or "\\" in base or
                "%" in parts.path or ".." in parts.path.split("/")):
            raise ValueError("MOODLE_BASE_URL must be an HTTPS Moodle installation URL without credentials or query parameters.")
        self.base_url = base
        self._origin = (parts.scheme, parts.hostname, parts.port or 443)
        self._prefix = parts.path.rstrip("/")
        self._username = os.environ.get("MOODLE_USERNAME", "")
        self._password = os.environ.get("MOODLE_PASSWORD", "")
        self._sso_issuer = os.environ.get("MOODLE_SSO_ISSUER", "").rstrip("/")
        if self._sso_issuer:
            issuer = urlsplit(self._sso_issuer)
            if (issuer.scheme != "https" or not issuer.hostname or issuer.username or issuer.password or
                    issuer.query or issuer.fragment or "\\" in self._sso_issuer or "%" in issuer.path or
                    ".." in issuer.path.split("/")):
                raise ValueError("MOODLE_SSO_ISSUER must be the trusted HTTPS Keycloak realm issuer URL.")
        self._state_dir = Path(os.environ.get("MOODLE_STATE_DIR", ".state")).resolve()
        self._state_file = self._state_dir / "moodle-session.json"
        self._max_file_bytes = int(os.environ.get("MOODLE_MAX_FILE_BYTES", str(8 * 1024 * 1024)))
        if self._max_file_bytes <= 0:
            raise ValueError("MOODLE_MAX_FILE_BYTES must be a positive integer.")
        self._lock = asyncio.Lock()
        self._playwright = self._browser = self._context = self._page = None
        self._login_in_progress = False
        self._oidc_callback_fields = None
        self._login_failure = None
        self._login_retry_at = None
        self._manual = False
        self._redirect_hops = 0
        self._blocked_navigation = asyncio.Event()

    def _site_url(self, path: str) -> str:
        if not isinstance(path, str) or not path or any(ord(c) < 32 for c in path) or "\\" in path:
            raise MoodleError("invalid_moodle_reference", "Use a reference returned by a Moodle reading tool.")
        parts = urlsplit(path)
        if parts.scheme or parts.netloc:
            if (parts.scheme, parts.hostname, parts.port or 443) != self._origin or parts.username or parts.password:
                raise MoodleError("invalid_moodle_reference", "The destination must belong to the configured Moodle site.")
            url = path
        else:
            if path.startswith("//"):
                raise MoodleError("invalid_moodle_reference", "The destination must belong to the configured Moodle site.")
            local_path = parts.path
            if self._prefix and local_path.startswith(self._prefix + "/"):
                url = urlunsplit(("https", urlsplit(self.base_url).netloc, local_path, parts.query, parts.fragment))
            else:
                url = self.base_url + "/" + path.lstrip("/")
        parsed = urlsplit(url)
        decoded = unquote(parsed.path)
        if (not decoded.startswith(self._prefix + "/") or ".." in decoded.split("/") or
                "\\" in decoded or unquote(decoded) != decoded):
            raise MoodleError("invalid_moodle_reference", "Invalid Moodle path.")
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))

    def _relative_path(self, url: str) -> str:
        return urlsplit(url).path[len(self._prefix):]

    def _read_url(self, path: str) -> str:
        url = self._site_url(path)
        parsed = urlsplit(url)
        relative = self._relative_path(url)
        parameters = parse_qsl(parsed.query, keep_blank_values=True)
        values = dict(parameters)
        if len(values) != len(parameters):
            raise MoodleError("invalid_moodle_reference", "Repeated parameters are not allowed.")
        allowed = {
            "/my/": set(), "/my/index.php": set(), "/my/courses.php": {"page"},
            "/course/view.php": {"id", "section"},
            "/course/section.php": {"id"},
            "/mod/page/view.php": {"id"},
            "/mod/book/view.php": {"id", "chapterid"},
            "/mod/folder/view.php": {"id"},
            "/mod/resource/view.php": {"id"},
            "/mod/assign/view.php": {"id"},
            "/mod/assign/index.php": {"id"},
        }
        permitted = allowed.get(relative)
        if (permitted is None or not values.keys() <= permitted or
                any(not re.fullmatch(r"[0-9]+", value) for value in values.values()) or
                ("id" in permitted and ("id" not in values or int(values["id"]) == 0))):
            raise MoodleError("invalid_moodle_reference", "Only supported Moodle reading pages are allowed.")
        return url

    def _file_url(self, path: str) -> str:
        url = self._site_url(path)
        parsed = urlsplit(url)
        parameters = parse_qsl(parsed.query, keep_blank_values=True)
        if (not re.fullmatch(r"/pluginfile\.php/[0-9]+/.+", self._relative_path(url)) or
                len(dict(parameters)) != len(parameters) or
                any(key != "forcedownload" or value not in {"0", "1"} for key, value in parameters)):
            raise MoodleError("invalid_moodle_reference", "Use a Moodle file reference returned by a reading tool.")
        return url

    async def _start(self):
        if self._browser is not None:
            return
        from playwright.async_api import async_playwright
        self._state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt":
            self._state_dir.chmod(0o700)
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(headless=not self._manual, chromium_sandbox=True)
        state = self._load_state()
        try:
            try:
                self._context = await self._browser.new_context(storage_state=state, service_workers="block", accept_downloads=False)
            except Exception:
                if state is None:
                    raise
                self._context = await self._browser.new_context(service_workers="block", accept_downloads=False)
            if not self._manual:
                await self._context.route("**/*", self._route)
            self._page = await self._context.new_page()
            self._page.set_default_timeout(15000)
        except Exception:
            await self.close()
            raise MoodleError("moodle_session_error", "Unable to open the private browser session. Check its storage and browser installation.") from None

    def _load_state(self):
        try:
            state = json.loads(self._state_file.read_text(encoding="utf-8"))
            if isinstance(state, dict) and isinstance(state.get("cookies"), list) and isinstance(state.get("origins"), list):
                return state
        except (OSError, ValueError):
            pass
        return None

    def _request_allowed(self, request) -> bool:
        if self._login_in_progress and self._sso_login_url(request.url):
            if request.method == "GET":
                return True
            if request.method == "POST" and urlsplit(request.url).path == urlsplit(self._sso_issuer).path + "/login-actions/authenticate":
                values = dict(parse_qsl(request.post_data or "", keep_blank_values=True))
                return values.get("username") == self._username and values.get("password") == self._password
            return False
        try:
            url = self._site_url(request.url)
        except (MoodleError, ValueError):
            return False
        path = self._relative_path(url)
        if request.method == "POST":
            if self._login_in_progress and self._oidc_callback_fields is not None and request.url == self.base_url + "/auth/oidc/" and request.resource_type == "document":
                fields = parse_qsl(request.post_data or "", keep_blank_values=True)
                return sorted(fields) == sorted(self._oidc_callback_fields.items())
            if self._login_in_progress and path == "/login/index.php":
                values = dict(parse_qsl(request.post_data or "", keep_blank_values=True))
                return values.get("username") == self._username and values.get("password") == self._password
            if path == "/lib/ajax/service.php":
                try:
                    calls = json.loads(request.post_data or "")
                    return bool(calls) and isinstance(calls, list) and all(
                        isinstance(call, dict) and call.get("methodname") in {
                            "core_course_get_enrolled_courses_by_timeline_classification",
                            "core_course_get_recent_courses", "core_course_get_enrolled_courses_for_logged_in_user",
                            "core_get_user_dates", "core_session_time_remaining",
                        } for call in calls
                    )
                except (ValueError, TypeError):
                    return False
            return False
        if request.method not in {"GET", "HEAD"}:
            return False
        if path == "/lib/ajax/service-nologin.php" and request.method == "GET":
            # Moodle renders course cards with public templates and localized strings.
            params = [value for key, value in parse_qsl(urlsplit(url).query) if key == "args"]
            if len(params) != 1:
                return False
            try:
                calls = json.loads(params[0])
            except ValueError:
                return False
            return isinstance(calls, list) and bool(calls) and all(
                        isinstance(call, dict) and call.get("methodname") in {
                            "core_output_load_template_with_dependencies", "core_get_string",
                            "core_output_load_fontawesome_icon_system_map",
                } for call in calls
            )
        try:
            self._read_url(url)
            return True
        except MoodleError:
            pass
        if path == "/login/index.php":
            parameters = parse_qsl(urlsplit(url).query, keep_blank_values=True)
            return not parameters or (
                self._login_in_progress and len(parameters) == 1 and parameters[0][0] == "testsession"
                and bool(re.fullmatch(r"[0-9]+", parameters[0][1]))
            )
        if self._login_in_progress and path == "/auth/oidc/":
            return True
        if self._login_in_progress and path == "/" and not urlsplit(url).query:
            return True
        if request.resource_type in {"stylesheet", "script", "font", "image"}:
            static_handlers = {
                "/theme/styles.php", "/theme/image.php", "/theme/font.php", "/theme/javascript.php",
                "/theme/yui_combo.php", "/lib/javascript.php", "/lib/requirejs.php",
            }
            return (any(path == handler or path.startswith(handler + "/") for handler in static_handlers) or
                    (path.startswith(("/theme/", "/pix/", "/lib/requirejs/", "/lib/javascript-static.js")) and
                     bool(re.search(r"\.(?:css|js|svg|png|jpg|jpeg|gif|webp|ico|woff2?|ttf)$", path))))
        return False

    def _sso_login_url(self, url: str) -> bool:
        if not self._sso_issuer:
            return False
        parsed = urlsplit(url)
        issuer = urlsplit(self._sso_issuer)
        return (
            (parsed.scheme, parsed.hostname, parsed.port or 443) ==
            (issuer.scheme, issuer.hostname, issuer.port or 443)
            and not parsed.username and not parsed.password and "\\" not in url
            and parsed.path in {
                issuer.path + "/protocol/openid-connect/auth",
                issuer.path + "/login-actions/authenticate",
            }
        )

    async def _route(self, route):
        from playwright.async_api import Error as PlaywrightError

        request = route.request
        try:
            main_navigation = (request.resource_type == "document" and self._page is not None
                               and request.frame == self._page.main_frame)
        except PlaywrightError:
            # The browser may already have detached the frame.
            main_navigation = False
        if not self._request_allowed(request):
            if main_navigation:
                self._blocked_navigation.set()
            await route.abort("blockedbyclient")
            return
        response = None
        try:
            overrides = {}
            if request.method == "POST" and self._relative_path(request.url) == "/lib/ajax/service.php":
                calls = json.loads(request.post_data)
                for call in calls:
                    if call["methodname"] == "core_course_get_enrolled_courses_by_timeline_classification":
                        call["args"].update(classification="allincludinghidden", offset=0, limit=0,
                                            customfieldname="", customfieldvalue="")
                overrides["post_data"] = json.dumps(calls)
            response = await route.fetch(max_redirects=0, **overrides)
            if 300 <= response.status < 400:
                target = urljoin(request.url, response.headers.get("location", ""))
                redirected = SimpleNamespace(url=target, method="GET", resource_type=request.resource_type)
                if main_navigation:
                    self._redirect_hops += 1
                if (not main_navigation or self._redirect_hops > 10 or
                        (request.method == "POST" and response.status in {307, 308}) or
                        not response.headers.get("location") or not self._request_allowed(redirected)):
                    raise MoodleError("moodle_read_failed", "Moodle redirected outside the supported reading pages.")
                # A browser redirect chain bypasses routing on later hops. A fresh
                # document navigation forces every destination through this gate.
                body = ('<!doctype html><html><head><meta name="referrer" content="no-referrer">'
                        '<meta http-equiv="refresh" content="0;url=' + escape(target, quote=True) + '">'
                        '</head><body></body></html>')
                fulfillment = dict(status=200, headers={"Content-Type": "text/html", "Referrer-Policy": "no-referrer"}, body=body)
            else:
                fulfillment = dict(response=response)
        except Exception:
            if main_navigation:
                self._blocked_navigation.set()
            await route.abort("blockedbyclient")
        else:
            try:
                await route.fulfill(**fulfillment)
            except PlaywrightError:
                # A superseded navigation can cancel an already-handled route.
                # Playwright reports the failed navigation to the page caller.
                pass
        finally:
            if response is not None:
                try:
                    await response.dispose()
                except PlaywrightError:
                    # The owning context may close while an aborted request unwinds.
                    pass

    async def _authenticated(self) -> bool:
        try:
            self._site_url(self._page.url)
        except MoodleError:
            return False
        return bool(await self._page.locator('a[href*="/login/logout.php"]').count())

    async def _wait_for_auth_page(self, *, allow_callback=False):
        selector = 'a[href*="/login/logout.php"], form input[name="password"]'
        if allow_callback:
            selector += ', form input[type="hidden"][name="code"]'
        ready = asyncio.create_task(self._page.locator(selector).first.wait_for(state="attached", timeout=15000))
        blocked = asyncio.create_task(self._blocked_navigation.wait())
        try:
            done, _ = await asyncio.wait({ready, blocked}, return_when=asyncio.FIRST_COMPLETED)
            if blocked in done:
                raise InterruptedLogin("moodle_login_required", "Sign-in navigation was interrupted. Manual recovery may be required.")
            await ready
        finally:
            ready.cancel()
            blocked.cancel()
            await asyncio.gather(ready, blocked, return_exceptions=True)

        if allow_callback and self._sso_login_url(self._page.url):
            form = self._page.locator('form:has(input[type="hidden"][name="code"])')
            if await form.count() == 1:
                await self._complete_oidc_callback(form)

    async def _complete_oidc_callback(self, form):
        # Keycloak's form_post response normally relies on JavaScript to submit.
        action = urljoin(self._page.url, await form.get_attribute("action") or "")
        if action != self.base_url + "/auth/oidc/" or (await form.get_attribute("method") or "").lower() != "post":
            raise MoodleError("moodle_login_required", "Unexpected school sign-in callback destination.")
        pairs = await form.locator('input[type="hidden"][name]').evaluate_all(
            "(inputs) => inputs.map(input => [input.name, input.value])"
        )
        fields = dict(pairs)
        if (len(fields) != len(pairs) or fields.keys() - {"code", "state", "iss", "session_state"} or
                not fields.get("code") or not fields.get("state") or fields.get("iss") != self._sso_issuer):
            raise MoodleError("moodle_login_required", "Unexpected school sign-in callback fields.")
        self._oidc_callback_fields = fields
        try:
            # Native submit omits the optional named submit button and sends only the grant fields.
            await form.evaluate("form => HTMLFormElement.prototype.submit.call(form)")
            await self._wait_for_auth_page()
        finally:
            self._oidc_callback_fields = None

    async def _navigate(self, url: str) -> str:
        try:
            self._redirect_hops = 0
            self._blocked_navigation.clear()
            response = await self._page.goto(url, wait_until="domcontentloaded")
            if response is not None and response.status >= 400:
                raise MoodleError("moodle_read_failed", "Moodle could not open the requested page.")
            await self._wait_for_auth_page()
            if not await self._authenticated():
                raise MoodleError("moodle_login_required", "The Moodle session has expired.")
            try:
                await self._page.wait_for_load_state("networkidle", timeout=10000)
            except Exception:
                pass
            if self._relative_path(url) in {"/my/", "/my/index.php", "/my/courses.php"}:
                await self._expand_course_list()
            final_url = self._read_url(self._page.url)
            original_path = self._relative_path(url)
            final_path = self._relative_path(final_url)
            dashboard_paths = {"/my/", "/my/index.php", "/my/courses.php"}
            original_values = dict(parse_qsl(urlsplit(url).query))
            final_values = dict(parse_qsl(urlsplit(final_url).query))
            if (original_path != final_path and not {original_path, final_path} <= dashboard_paths) or any(
                    final_values.get(key) != value for key, value in original_values.items()):
                raise MoodleError("moodle_read_failed", "Moodle redirected away from the requested course item.")
            return await self._page.content()
        except MoodleError:
            raise
        except Exception:
            if not await self._authenticated():
                raise MoodleError("moodle_login_required", "Reconnect Moodle with `python session.py login`.") from None
            raise MoodleError("moodle_read_failed", "Moodle could not open the requested page.") from None

    async def _expand_course_list(self):
        # Moodle renders enrollment cards through its session-authenticated read AJAX endpoint.
        root = self._page.locator('[data-region="myoverview"]')
        if not await root.count():
            root = self._page.locator('[data-block="myoverview"]')
        if not await root.count():
            return
        try:
            await root.locator('a[href*="/course/view.php?id="], [data-region="empty-message"]').first.wait_for(timeout=15000)
        except Exception:
            raise MoodleError("moodle_read_failed", "The complete enrolled-course list did not load. Check this Moodle theme's overview support.") from None

    async def _save(self):
        state = await self._context.storage_state()
        hostname = urlsplit(self.base_url).hostname
        state["cookies"] = [cookie for cookie in state["cookies"] if cookie["domain"].lstrip(".") == hostname]
        origins = []
        for entry in state["origins"]:
            parsed = urlsplit(entry["origin"])
            if (parsed.scheme, parsed.hostname, parsed.port or 443) == self._origin:
                origins.append(entry)
        state["origins"] = origins
        temporary = self._state_file.with_suffix(".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump(state, output)
        temporary.replace(self._state_file)
        if os.name != "nt":
            self._state_file.chmod(0o600)

    async def _login(self):
        if not self._username or not self._password:
            raise MoodleError("moodle_login_required", "Set MOODLE_USERNAME and MOODLE_PASSWORD, or run `python session.py login` in a private graphical session.")
        self._login_in_progress = True
        original_page = self._page
        authentication_context = None
        try:
            authentication_context = await self._browser.new_context(
                storage_state=await self._context.storage_state(),
                java_script_enabled=False, service_workers="block", accept_downloads=False,
            )
            await authentication_context.route("**/*", self._route)
            self._page = await authentication_context.new_page()
            self._page.set_default_timeout(15000)
            self._redirect_hops = 0
            self._blocked_navigation.clear()
            await self._page.goto(self.base_url + "/login/index.php", wait_until="domcontentloaded")
            await self._wait_for_auth_page()
            if await self._authenticated():
                await self._context.add_cookies(self._moodle_cookies(await authentication_context.cookies()))
                await self._save()
                return
            form = self._page.locator('form:has(input[name="username"]):has(input[name="password"])')
            if await form.count() != 1:
                raise MoodleError("moodle_login_required", "This site needs interactive sign-in. Run `python session.py login` in a private graphical session.")
            action = await form.get_attribute("action") or self._page.url
            destination = urljoin(self._page.url, action)
            sso_form = self._sso_login_url(self._page.url) and self._sso_login_url(destination)
            if sso_form:
                if urlsplit(destination).path != urlsplit(self._sso_issuer).path + "/login-actions/authenticate":
                    raise MoodleError("moodle_login_required", "The SSO form destination is unsupported. Complete interactive sign-in with `python session.py login`.")
            else:
                destination = self._site_url(destination)
            if not sso_form and (self._relative_path(destination) != "/login/index.php" or urlsplit(destination).query):
                raise MoodleError("moodle_login_required", "The login form uses another destination. Complete interactive sign-in with `python session.py login`.")
            method = (await form.get_attribute("method") or "get").lower()
            if method != "post":
                raise MoodleError("moodle_login_required", "The login form is unsupported. Complete interactive sign-in with `python session.py login`.")
            await form.locator('input[name="username"]').fill(self._username)
            await form.locator('input[name="password"]').fill(self._password)
            self._redirect_hops = 0
            self._blocked_navigation.clear()
            await form.locator('button[type="submit"], input[type="submit"]').first.click()
            await self._wait_for_auth_page(allow_callback=sso_form)
            try:
                await self._page.wait_for_load_state("networkidle", timeout=15000)
            except Exception:
                pass
            if not await self._authenticated():
                raise MoodleError("moodle_login_required", "Login was rejected or requires an interactive step. Check the credentials and restart, or run `python session.py login`.")
            await self._context.add_cookies(self._moodle_cookies(await authentication_context.cookies()))
            await self._save()
        except MoodleError:
            raise
        except Exception:
            raise MoodleError("moodle_login_required", "Automatic login could not finish. Check the credentials and restart, or run `python session.py login` in a private graphical session.") from None
        finally:
            self._page = original_page
            if authentication_context is not None:
                await authentication_context.close()
            self._login_in_progress = False

    def _moodle_cookies(self, cookies):
        hostname = urlsplit(self.base_url).hostname
        return [cookie for cookie in cookies if cookie["domain"].lstrip(".") == hostname]

    async def _read_with_renewal(self, operation):
        # Reads hold the session lock. Allow one later request to retry a
        # blocked navigation without repeatedly submitting credentials.
        if self._login_retry_at is not None and monotonic() < self._login_retry_at:
            raise MoodleError("moodle_login_interrupted", "Try reading Moodle again in five minutes.")
        if self._login_failure:
            raise self._login_failure
        try:
            return await operation()
        except MoodleError as error:
            if error.code != "moodle_login_required":
                raise
        try:
            await self._login()
            self._login_retry_at = None
        except MoodleError as error:
            if isinstance(error, InterruptedLogin) and self._login_retry_at is None:
                self._login_retry_at = monotonic() + 300
                raise MoodleError("moodle_login_interrupted", "Try reading Moodle again in five minutes.") from error
            if error.code == "moodle_login_required":
                self._login_failure = error
            raise
        return await operation()

    async def _assignment_html(self, url: str) -> str:
        """Read server-rendered assignment pages with the browser's authenticated cookies."""
        from bs4 import BeautifulSoup, SoupStrainer

        course_index = self._relative_path(url) == "/mod/assign/index.php"
        for _ in range(2):
            response = await self._context.request.get(url, max_redirects=0)
            try:
                if response.status in {301, 302, 303, 307, 308}:
                    target = urljoin(url, response.headers.get("location", ""))
                    if self._sso_login_url(target) or target.split("?", 1)[0] == self.base_url + "/login/index.php":
                        raise MoodleError("moodle_login_required", "The Moodle session has expired.")
                    # Newer Moodle versions replace the legacy per-module index with an overview.
                    parts = urlsplit(target)
                    expected = parse_qsl(urlsplit(url).query) + [("expand[]", "assign")]
                    if (course_index and target.split("?", 1)[0] == self.base_url + "/course/overview.php"
                            and sorted(parse_qsl(parts.query, keep_blank_values=True)) == sorted(expected)):
                        url = target
                        course_index = False
                        continue
                    raise MoodleError("moodle_read_failed", "Unexpected redirect while reading assignments.")
                if response.status == 401:
                    raise MoodleError("moodle_login_required", "The Moodle session has expired.")
                if response.status != 200:
                    raise MoodleError("moodle_read_failed", f"Moodle returned HTTP {response.status} for the assignment page.")
                html = await response.text()
                links = BeautifulSoup(html, "html.parser", parse_only=SoupStrainer("a"))
                if not links.select_one('a[href*="/login/logout.php"]'):
                    raise MoodleError("moodle_login_required", "The assignment page requires a Moodle session.")
                return html
            finally:
                await response.dispose()
        raise MoodleError("moodle_read_failed", "The assignment overview could not be opened.")

    async def html(self, path: str) -> str:
        url = self._read_url(path)
        async with self._lock:
            await self._start()
            if self._relative_path(url) in {"/mod/assign/index.php", "/mod/assign/view.php"}:
                return await self._read_with_renewal(lambda: self._assignment_html(url))
            return await self._read_with_renewal(lambda: self._navigate(url))

    def file_url(self, path: str) -> str:
        if isinstance(path, str) and path.isascii() and path.isdigit() and int(path) > 0:
            path = f"/mod/resource/view.php?id={int(path)}"
        try:
            url = self._read_url(path)
            if self._relative_path(url) != "/mod/resource/view.php":
                raise MoodleError("invalid_moodle_reference", "A file reference is required.")
        except MoodleError:
            url = self._file_url(path)
        return url

    async def file(self, path: str) -> tuple[str, str, bytes]:
        url = self.file_url(path)
        from downloads import download
        async with self._lock:
            await self._start()
            try:
                return await self._read_with_renewal(lambda: download(self, url))
            except MoodleError:
                raise
            except Exception:
                raise MoodleError("moodle_download_failed", "The file download could not finish.") from None

    async def close(self):
        if self._browser is not None:
            await self._browser.close()
        if self._playwright is not None:
            await self._playwright.stop()
        self._playwright = self._browser = self._context = self._page = None


async def _manual_login():
    session = Session()
    session._manual = True
    try:
        await session._start()
        await session._page.goto(session.base_url + "/login/index.php")
        print("Sign in in the private browser window. Waiting up to five minutes for your Moodle dashboard.")
        async with asyncio.timeout(300):
            while not await session._authenticated():
                await asyncio.sleep(1)
        await session._save()
        print("Moodle session saved. Restart the MCP service to load it.")
    except TimeoutError:
        raise MoodleError("moodle_login_required", "Interactive sign-in timed out. Run the login command again.") from None
    finally:
        await session.close()


if __name__ == "__main__":
    import sys
    from dotenv import load_dotenv
    load_dotenv(".env", interpolate=False)
    if sys.argv[1:] != ["login"]:
        raise SystemExit("Usage: python session.py login")
    try:
        asyncio.run(_manual_login())
    except (MoodleError, ValueError) as error:
        raise SystemExit(str(error)) from None
